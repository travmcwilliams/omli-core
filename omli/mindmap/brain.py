"""Resolve the mind-map's ideation brain from the Model Registry.

The recommender (`recommend.py`) and the sidebar actions (`analyze` / `ask a
project`) take an injectable ``Generate`` (prompt -> completion). This module
builds one from the registry's provider-adapter table so that:

* HARD CONSTRAINT #1 holds — no concrete model is named in code beyond a single
  configurable default id (`$OMLI_MINDMAP_MODEL`, default the hosted Claude Fable
  5 entry). The model, endpoint and key-env all live in the registry.
* the gate sandwich in `recommend.py` is preserved — this is only the model seam
  that sits *between* the pre/post gates (Primitive 2).
* a missing API key or unreachable endpoint degrades gracefully: `invoke` raises
  ``ModelError``, which the recommender already catches and answers from the
  deterministic offline expansion, so the canvas never stalls.

Returns ``None`` when nothing usable resolves (bad path / unknown id / no adapter)
so callers fall back to their local default generator.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Sequence, Tuple

from omli.mindmap.expand import Generate
from omli.models.errors import ModelError

# The only model id named here, and it is overridable + lives fully in the
# registry. Default: the hosted ideation brain the user selected for the canvas.
_DEFAULT_MODEL_ID = "claude-fable-5"

# Local-first consult ladder: smallest/fastest registry model first, one bigger
# local fallback. Hosted escalation (Opus / Fable) is deliberately NOT on the
# automatic ladder — it is an explicit user action (the canvas offers it), and it
# runs through the subscription Claude CLI, never a metered API key (the viz
# server strips those at startup). Override ids with $OMLI_MINDMAP_LADDER
# (comma-separated registry ids).
_DEFAULT_LADDER: Tuple[str, ...] = ("llama3.2-3b", "llama3.1-8b")
# Per-rung call timeout (seconds); the last value repeats for extra rungs. Short
# on purpose — a rung that can't answer quickly should yield to the next one,
# not hold the canvas hostage.
_LADDER_TIMEOUTS: Tuple[float, ...] = (300.0, 300.0)


class LadderGenerate:
    """A ``Generate`` that tries (model_id, generate) rungs in order.

    First completion wins; every failure is recorded. ``used`` names the rung
    that answered and ``errors`` lists what each earlier rung said — so the
    caller can report honestly which brain produced the ideas (or why none did).
    Raises ``ModelError`` when every rung fails, which the recommender already
    catches for its deterministic offline fallback.
    """

    def __init__(self, rungs: Sequence[Tuple[str, Generate]]) -> None:
        self._rungs = list(rungs)
        self.used: Optional[str] = None
        self.errors: list[str] = []

    def __call__(self, prompt: str) -> str:
        for model_id, gen in self._rungs:
            try:
                out = gen(prompt)
                self.used = model_id
                return out
            except ModelError as exc:
                self.errors.append(f"{model_id}: {exc}")
            except Exception as exc:  # a rung must never take the ladder down
                self.errors.append(f"{model_id}: {type(exc).__name__}: {exc}")
        raise ModelError("all ladder models failed: " + "; ".join(self.errors))


def mindmap_ladder(
    registry_path: str | Path,
    *,
    model_ids: Optional[Sequence[str]] = None,
) -> Optional[LadderGenerate]:
    """The default consult brain: small fast local models first, in order.

    ``model_ids`` overrides the rungs; otherwise ``$OMLI_MINDMAP_LADDER`` then
    the local default. Unresolvable ids are skipped. Returns ``None`` only when
    no rung resolves at all (callers then fall back to their local default).
    """
    env_ladder = [s.strip() for s in os.environ.get("OMLI_MINDMAP_LADDER", "").split(",")
                  if s.strip()]
    # $OMLI_MINDMAP_MODEL (the older single-model override) still wins when no
    # explicit ladder is configured — it becomes a one-rung ladder.
    env_single = os.environ.get("OMLI_MINDMAP_MODEL", "").strip()
    ids = (list(model_ids) if model_ids
           else env_ladder or ([env_single] if env_single else list(_DEFAULT_LADDER)))
    rungs: list[Tuple[str, Generate]] = []
    for i, mid in enumerate(ids):
        timeout = _LADDER_TIMEOUTS[min(i, len(_LADDER_TIMEOUTS) - 1)]
        gen = mindmap_generate(registry_path, model_id=mid, timeout_s=timeout)
        if gen is not None:
            rungs.append((mid, gen))
    return LadderGenerate(rungs) if rungs else None


def mindmap_generate(
    registry_path: str | Path,
    *,
    model_id: Optional[str] = None,
    timeout_s: Optional[float] = None,
) -> Optional[Generate]:
    """Build a ``Generate`` for the mind-map's ideation model, or ``None``.

    ``model_id`` overrides the id; otherwise ``$OMLI_MINDMAP_MODEL`` then the
    hosted-fable default. ``timeout_s`` bounds the adapter's transport wait (the
    ladder passes short per-rung budgets). The returned callable performs ONE
    model call per prompt through the registry's adapter; transport/endpoint
    failures surface as ``ModelError`` for the caller's offline fallback to catch.
    """
    from omli.models.provider import (
        EchoProvider,
        Message,
        ModelRequest,
        OllamaProvider,
        OpenAICompatibleProvider,
        SamplingParams,
        default_provider_table,
    )
    from omli.models.registry import load_registry

    try:
        reg = load_registry(registry_path)
    except Exception:
        return None

    mid = model_id or os.environ.get("OMLI_MINDMAP_MODEL") or _DEFAULT_MODEL_ID
    try:
        entry = reg.get(mid)
    except KeyError:
        return None

    if timeout_s is None:
        providers = default_provider_table()
    else:
        providers = {
            "echo": EchoProvider(),
            "ollama": OllamaProvider(timeout_s=timeout_s),
            "openai-compatible": OpenAICompatibleProvider(timeout_s=timeout_s),
        }
    provider = providers.get(entry.adapter)
    if provider is None:
        return None

    params = SamplingParams(
        temperature=entry.params_default.temperature,
        max_tokens=entry.capabilities.max_output_tokens,
        num_ctx=entry.params_default.num_ctx,
        keep_alive=entry.params_default.keep_alive,
    )

    def generate(prompt: str) -> str:
        response = provider.invoke(
            entry,
            ModelRequest(messages=(Message(role="user", content=prompt),), params=params),
        )
        return response.text

    return generate
