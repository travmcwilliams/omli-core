"""Run one chain-of-thought end to end: resolve a model, reason, persist, seal.

This ties the pieces together the way omli.mindmap.checkpoint.checkpoint_board does — it
is a service function, not an orchestrator: it owns no state and drives nothing on a
schedule. The model is resolved through ``omli.models.factory.make_model`` (the single
provider seam), so the caller names a provider/model string and never an adapter class —
that is the model/connection-agnostic boundary.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from omli.cot.artifacts import DEFAULT_STORE, record_continuation, record_trace
from omli.cot.engine import (
    Generate,
    continue_reasoning,
    reason,
    suggest_next_steps,
)
from omli.cot.models import ThoughtNode, ThoughtTrace
from omli.cot.store import save_trace
from omli.models.factory import make_model
from omli.models.spec import ModelSpec
from omli.packs.loader import load_pack

_REPO = Path(__file__).resolve().parents[2]
_PACK_PATH = _REPO / "packs" / "cot.yaml"


def _resolve_generate(provider: str, model: str) -> tuple[Generate, str, str]:
    """Build a ``generate`` from a provider/model string via the factory seam.

    Returns (generate, provider, model) with the resolved names echoed back. Falls back
    to the echo provider on an unknown provider so a run never hard-fails on config.
    """
    try:
        spec = ModelSpec(provider=provider or "echo", model=model or "stub-local")
        client = make_model(spec)
    except Exception:
        spec = ModelSpec(provider="echo", model="stub-local")
        client = make_model(spec)
    return client.generate, spec.provider, spec.model


def run_reasoning(
    question: str,
    *,
    provider: str = "echo",
    model: str = "stub-local",
    generate: Optional[Generate] = None,
    persist: bool = True,
    store_path: str | Path = DEFAULT_STORE,
) -> tuple[ThoughtTrace, dict[str, Any]]:
    """Reason about ``question`` and (optionally) persist + seal the trace.

    Returns (trace, refs) where refs is the artifact-chain id map ({} when not persisted).
    ``generate`` is injectable for tests; otherwise it is resolved from provider/model.
    """
    pack = load_pack(_PACK_PATH)
    trace_id = uuid.uuid4().hex[:16]
    created_at = datetime.now(timezone.utc).isoformat()

    if generate is None:
        generate, provider, model = _resolve_generate(provider, model)

    trace = reason(question, pack=pack, trace_id=trace_id, generate=generate,
                   provider=provider, model=model, created_at=created_at)

    refs: dict[str, Any] = {}
    if persist:
        save_trace(trace)
        refs = record_trace(trace, store_path=store_path)
    return trace, refs


def run_continuation(
    question: str,
    nodes: list[dict[str, Any]],
    steer: str,
    *,
    from_id: Optional[str] = None,
    prior_trace_id: str = "",
    provider: str = "echo",
    model: str = "stub-local",
    generate: Optional[Generate] = None,
    persist: bool = True,
    store_path: str | Path = DEFAULT_STORE,
) -> tuple[ThoughtTrace, dict[str, Any]]:
    """Extend an existing tree with a steered continuation; seal it as a linked chain.

    ``nodes`` is the current tree (as dicts, from the client). Returns (trace, refs) where
    trace.nodes are the NEW nodes only. ``prior_trace_id`` links the sealed chain to the
    trace being continued.
    """
    pack = load_pack(_PACK_PATH)
    existing = [ThoughtNode.from_dict(n) for n in nodes]
    trace_id = uuid.uuid4().hex[:16]
    created_at = datetime.now(timezone.utc).isoformat()

    if generate is None:
        generate, provider, model = _resolve_generate(provider, model)

    trace = continue_reasoning(question, existing, steer, pack=pack, trace_id=trace_id,
                               from_id=from_id, generate=generate, provider=provider,
                               model=model, created_at=created_at)
    branch = from_id or (existing[-1].id if existing else "root")

    refs: dict[str, Any] = {}
    if persist and trace.nodes:
        refs = record_continuation(trace, prior_trace_id=prior_trace_id or trace_id,
                                   steer=steer, from_id=branch, store_path=store_path)
    refs["trace_id"] = trace.id
    return trace, refs


def run_suggestions(
    question: str,
    nodes: list[dict[str, Any]],
    *,
    provider: str = "echo",
    model: str = "stub-local",
    generate: Optional[Generate] = None,
    k: int = 3,
) -> list[str]:
    """Propose up to ``k`` next-step steers grounded in the current tree."""
    pack = load_pack(_PACK_PATH)
    existing = [ThoughtNode.from_dict(n) for n in nodes]
    if generate is None:
        generate, provider, model = _resolve_generate(provider, model)
    return suggest_next_steps(question, existing, pack=pack, generate=generate, k=k)
