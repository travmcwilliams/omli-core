"""The mandatory deterministic FLOOR gate around every shared model transport (Claim 1).

What this file enforces -- and only this:

  pre  : the input is not empty (some message has non-whitespace content); the total input
         is at most the cap (``DEFAULT_MAX_INPUT_CHARS`` unless the request names another --
         from pack data via Agent.run); and, where the request carries a
         sensitivity value, no local-model-only tag (``omli.sensitivity``) is sent to a
         non-local provider kind.
  post : the output is not empty (non-whitespace text, or at least one tool call).

Each check emits ONE gate event -- ``floor_pre`` / ``floor_post`` with ``passed`` -- to
in-process subscribers (``subscribe``) and to the durable event sink when it is enabled.
A before-call block raises ``FloorInputBlocked`` and an after-call block raises
``FloorOutputBlocked`` -- distinct types, both ``ModelError``s, so a direct caller never
gets empty text back silently. ``Agent.run`` treats ``FloorInputBlocked`` as an error
(``model_error``, writes nothing) and ``FloorOutputBlocked`` as a post-gate rejection
(may escalate within its bounds; else ``blocked_post``, writes nothing).

Where it is applied (the mechanism):

* ``ModelProvider.__init_subclass__`` (omli/models/provider.py) wraps the ``invoke`` that
  each subclass defines, at class-creation time. Every provider -- the shipped adapters,
  ``EchoProvider``, and test doubles that override ``invoke`` -- is gated without opting
  in. A context-local depth counter makes a subclass that calls ``super().invoke`` gated
  once, not twice.
* ``ModelClient.__init_subclass__`` (omli/models/base.py) wraps each subclass's own
  ``generate`` the same way (``gate_generate``): LocalEchoModel, OllamaModel and any later
  subclass. A client names its ``provider_kind`` as a class attribute.
* ``generate_completion`` (omli/models/ollama.py) calls ``check_pre`` / ``check_post``
  explicitly.
* The two embedding call sites (omli/vectors/embedder.py, omli/notes/embed.py) call
  ``check_pre`` only: their output is a vector, so the after-call check does not apply,
  and they have no sensitivity value at the call, so the route check does not run there.

This is a FLOOR, not the pack's gates: it knows no domain and no pack. Agent.run still
applies its pack-specific PreGate/PostGate on top. Code that reaches a model WITHOUT going
through these transports is caught by ``tests/test_model_endpoint_static.py``, which fails
unless the site is on its allow-list (with a reason).
"""

from __future__ import annotations

import contextvars
import functools
import itertools
import threading
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from omli.models.errors import ModelError
from omli.sensitivity import blocked_nonlocal_model_tags

#: THE one named default for the floor's input-size cap (characters per call). ~1M chars is
#: far beyond any context window in the registry, so only runaway input trips it. Override
#: per call with ``ModelRequest.floor_max_input_chars``; ``Agent.run`` fills that from pack
#: data (``thresholds.floor_max_input_chars``). Distinct from the pack's own, tighter
#: ``thresholds.max_input_chars``, which TRUNCATES the prompt rather than refusing it.
DEFAULT_MAX_INPUT_CHARS = 1_000_000

Handler = Callable[[str, Mapping[str, Any]], None]
_HANDLERS: list[Handler] = []
_LOCK = threading.Lock()
_SEQ = itertools.count(1)
_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar("omli_floor_depth", default=0)


class FloorGateBlocked(ModelError):
    """The floor gate refused a model call (``stage`` = "pre" or "post"). Never raised
    directly: see the two distinct subclasses."""

    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(f"floor gate ({stage}) blocked: {reason}")
        self.stage = stage
        self.reason = reason


class FloorInputBlocked(FloorGateBlocked):
    """BEFORE the call: empty input, oversized input, or local-only data to a non-local
    provider. An error: the model was never called."""

    def __init__(self, reason: str) -> None:
        super().__init__("pre", reason)


class FloorOutputBlocked(FloorGateBlocked):
    """AFTER the call: the model answered with nothing. Raised so empty text is never
    returned silently; ``Agent.run`` treats it as a post-gate REJECTION (owner ruling
    2026-11-18) and the eval / shadow harnesses score it as a failed case."""

    def __init__(self, reason: str) -> None:
        super().__init__("post", reason)


def subscribe(handler: Handler) -> Callable[[], None]:
    """Receive every floor event as ``handler(name, payload)``. Returns an unsubscribe."""
    with _LOCK:
        _HANDLERS.append(handler)

    def unsubscribe() -> None:
        with _LOCK:
            if handler in _HANDLERS:
                _HANDLERS.remove(handler)
    return unsubscribe


def _emit(name: str, payload: dict) -> None:
    with _LOCK:
        handlers = list(_HANDLERS)
    for handler in handlers:
        try:
            handler(name, payload)
        except Exception:
            pass  # an observer must never change the gate's decision
    from omli.events import sink  # lazy: models must not import events at module load
    sink.record(name, payload, next(_SEQ))


def check_pre(texts: Iterable[str], *, model_id: str, provider_kind: Optional[str],
              sensitivity: Sequence[str] | None = None, transport: str = "",
              max_input_chars: Optional[int] = None) -> None:
    cap = int(max_input_chars) if max_input_chars else DEFAULT_MAX_INPUT_CHARS
    texts = [t if isinstance(t, str) else str(t) for t in texts]
    size = sum(len(t) for t in texts)
    tags = list(sensitivity or ())
    reason = ""
    if not any(t.strip() for t in texts):
        reason = "empty input"
    elif size > cap:
        reason = f"input of {size} chars exceeds the floor cap of {cap}"
    elif tags:
        blocked = blocked_nonlocal_model_tags(tags, provider_kind)
        if blocked:
            reason = (f"sensitivity-local-only: tags={list(blocked)} block "
                      f"provider_kind={provider_kind!r}")
    _emit("floor_pre", {"passed": not reason, "reason": reason, "model": model_id,
                        "provider_kind": provider_kind, "input_chars": size,
                        "sensitivity": tags, "transport": transport, "cap": cap})
    if reason:
        raise FloorInputBlocked(reason)


def check_post(text: Optional[str], *, model_id: str, tool_calls: int = 0,
               transport: str = "") -> None:
    text = text if isinstance(text, str) else ""
    reason = "" if (text.strip() or tool_calls) else "empty output"
    _emit("floor_post", {"passed": not reason, "reason": reason, "model": model_id,
                         "output_chars": len(text), "tool_calls": tool_calls,
                         "transport": transport})
    if reason:
        raise FloorOutputBlocked(reason)


def gate_invoke(invoke: Callable) -> Callable:
    """Wrap a ``ModelProvider.invoke(self, entry, request)`` with the floor."""
    if is_gated(invoke):
        return invoke

    @functools.wraps(invoke)
    def gated(self, entry, request):
        if _DEPTH.get() > 0:                    # an outer gated invoke already checked
            return invoke(self, entry, request)
        transport = type(self).__name__
        check_pre((m.content for m in getattr(request, "messages", ()) or ()),
                  model_id=getattr(entry, "model_id", "?"),
                  provider_kind=getattr(entry, "provider_kind", None),
                  sensitivity=getattr(request, "sensitivity", ()), transport=transport,
                  max_input_chars=getattr(request, "floor_max_input_chars", None))
        token = _DEPTH.set(_DEPTH.get() + 1)
        try:
            response = invoke(self, entry, request)
        finally:
            _DEPTH.reset(token)
        check_post(getattr(response, "text", ""), model_id=getattr(entry, "model_id", "?"),
                   tool_calls=len(getattr(response, "tool_calls", ()) or ()),
                   transport=transport)
        return response

    gated.__floor_gated__ = True  # type: ignore[attr-defined]
    return gated


def gate_generate(generate: Callable) -> Callable:
    """Wrap a ``ModelClient.generate(self, prompt, *args, **kwargs) -> str`` with the floor.
    ModelClient carries no sensitivity, so only the non-empty and size checks run before."""
    if is_gated(generate):
        return generate

    @functools.wraps(generate)
    def gated(self, prompt, *args, **kwargs):
        if _DEPTH.get() > 0:                    # an outer gated generate already checked
            return generate(self, prompt, *args, **kwargs)
        transport = type(self).__name__
        model_id = str(getattr(self, "name", "?"))
        check_pre([prompt], model_id=model_id,
                  provider_kind=getattr(self, "provider_kind", None), transport=transport)
        token = _DEPTH.set(_DEPTH.get() + 1)
        try:
            text = generate(self, prompt, *args, **kwargs)
        finally:
            _DEPTH.reset(token)
        check_post(text, model_id=model_id, transport=transport)
        return text

    gated.__floor_gated__ = True  # type: ignore[attr-defined]
    return gated


def is_gated(fn: Any) -> bool:
    return bool(getattr(fn, "__floor_gated__", False))
