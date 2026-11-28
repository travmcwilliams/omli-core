"""Deterministic gates around the chain-of-thought model call (Primitive 2).

Pure, synchronous, pack-driven. The pre-gate decides whether the model may run at all
(scope + length). The post-gate validates and normalizes each step the model emits and
enforces the tree's shape (required fields, known kind, depth/breadth/size caps). An LLM
is never the first or last decision-maker — these functions are.
"""

from __future__ import annotations

from typing import Any, Mapping

from omli.cot.models import _KIND_SET
from omli.gates.result import GateResult


def pre_gate(question: str, thresholds: Mapping[str, Any]) -> GateResult:
    """Decide whether the model may reason on ``question`` at all."""
    q = (question or "").strip()
    if not q:
        return GateResult(False, reason="empty question", tags=("out_of_scope",))
    max_chars = int(thresholds.get("max_question_chars", 2000))
    if len(q) > max_chars:
        return GateResult(False, reason=f"question exceeds {max_chars} chars",
                          tags=("out_of_scope",))
    return GateResult(True, tags=("scoped",))


def clean_step(
    raw: Any,
    *,
    required_fields: tuple[str, ...],
    fallback_kind: str = "thought",
) -> dict[str, Any] | None:
    """Validate and normalize one raw model step into a node dict, or drop it.

    Enforces ``required_fields`` (the pack's contract), coerces an unknown kind to
    ``fallback_kind``, and trims text. Returns None when the step cannot be salvaged —
    the caller drops it rather than letting a malformed step reach the tree.
    """
    if not isinstance(raw, dict):
        return None
    for fld in required_fields:
        if fld not in raw or raw.get(fld) in (None, ""):
            return None
    text = " ".join(str(raw.get("text", "")).split()).strip()
    if not text:
        return None
    kind = str(raw.get("kind", "")).strip().lower()
    if kind not in _KIND_SET:
        kind = fallback_kind
    parent = raw.get("parent_id", raw.get("parent"))
    return {
        "id": str(raw["id"]).strip(),
        "text": text[:280],
        "kind": kind,
        "parent_id": str(parent).strip() if parent not in (None, "") else None,
    }


def within_limits(
    depth: int,
    sibling_count: int,
    total_nodes: int,
    thresholds: Mapping[str, Any],
) -> bool:
    """Post-gate shape check: would adding this node stay within the pack's caps?"""
    if depth > int(thresholds.get("max_depth", 6)):
        return False
    if sibling_count >= int(thresholds.get("max_breadth", 4)):
        return False
    if total_nodes >= int(thresholds.get("max_nodes", 24)):
        return False
    return True
