"""One turn = one resolved model speaking through the provider boundary.

The theater never names a concrete model: it is handed a ``ModelEntry`` (resolved from the
registry by the pack's ``model_id``) and the adapter table, builds a normalized
``ModelRequest`` from the running history, invokes the adapter, and stamps a ``ModelRef``
so the resulting artifact records exactly which model — and which served digest — produced
it (Increment 2 provenance). Transport failures surface as ``ModelError`` for the caller's
gate to route.
"""

from __future__ import annotations

from typing import Optional, Sequence, Tuple

from omli.artifacts.provenance import ModelRef
from omli.models.provider import (
    Message,
    ModelRequest,
    ModelResponse,
    ProviderTable,
    SamplingParams,
)
from omli.models.registry import ModelEntry


def build_messages(
    system: str,
    history: Sequence[Tuple[str, str]],
    user: str,
) -> Tuple[Message, ...]:
    """Assemble a chat history: a system persona, prior (speaker, text) turns, then the prompt.

    Prior turns are flattened to ``user`` messages tagged with the speaker, so a small SLM
    sees who said what without needing multi-party role support.
    """
    msgs: list[Message] = []
    if system.strip():
        msgs.append(Message("system", system.strip()))
    for speaker, text in history:
        if text.strip():
            msgs.append(Message("user", f"[{speaker}] {text.strip()}"))
    msgs.append(Message("user", user.strip()))
    return tuple(msgs)


def _params(entry: ModelEntry) -> SamplingParams:
    d = entry.params_default
    return SamplingParams(
        temperature=d.temperature,
        top_p=d.top_p,
        max_tokens=d.max_tokens,
        stop=d.stop,
        num_ctx=d.num_ctx,
        keep_alive=d.keep_alive,
    )


def speak(
    entry: ModelEntry,
    providers: ProviderTable,
    messages: Sequence[Message],
    *,
    registry_version: str,
    output_schema: Optional[dict] = None,
) -> Tuple[ModelResponse, ModelRef]:
    """Invoke one model turn and return its response plus the ModelRef to stamp into provenance."""
    adapter = providers.get(entry.adapter)
    if adapter is None:
        raise KeyError(f"no provider adapter for {entry.adapter!r}")
    request = ModelRequest(
        messages=tuple(messages),
        params=_params(entry),
        output_schema=output_schema,
    )
    response = adapter.invoke(entry, request)
    ref = ModelRef(
        model_id=entry.model_id,
        registry_version=registry_version,
        pin=entry.pin.ref,
        quant=entry.pin.quant,
        reproducible=entry.reproducible,
        served_model_id=response.served_model_id,
    )
    return response, ref
