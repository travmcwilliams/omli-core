"""Inline RAG for pages/forms — type into a field, get relevant context back.

Two surfaces, deliberately split by cost so the fast path is always cheap:

* :func:`suggest` — a deterministic retrieval list. No model, milliseconds warm.
  This is what a form's live "as-you-type" list calls; every form can afford it.
* :func:`summarize` — retrieval **plus** one grounded model call, wrapped by a
  deterministic pre-gate and post-gate (Primitive 2: an LLM is never the first or
  last decision-maker). Opt-in per form and meant to be fired sparingly (on an idle
  debounce, superseded calls aborted), never on every keystroke.

Both are read-only: this is an ephemeral UI affordance, so nothing is written to the
artifact chain — there is no per-keystroke successor to flood the append-only log.
Retrieval is the existing hub TF-IDF corpus (:func:`omli.mindmap.retrieve.retrieve`);
the model seam and offline fallback mirror the mind-map/omlion path.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from omli.gates.result import GateResult

# Injectable seams (mirroring omlion/expand) so tests stay hermetic and offline.
Retrieve = Callable[..., list[dict[str, Any]]]
Generate = Callable[[str], str]

# Deterministic bounds — generic caps, not domain thresholds, so they live here and
# not in a pack. A form field is a query, not a payload.
MAX_QUERY = 2000
MAX_SUMMARY = 600
MAX_K = 20


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def _resolve_retrieve(retrieve: Optional[Retrieve]) -> Optional[Retrieve]:
    if retrieve is not None:
        return retrieve
    try:
        from omli.mindmap.retrieve import retrieve as _r
        return _r
    except Exception:
        return None


def suggest(query: str, k: int = 5, *,
            retrieve: Optional[Retrieve] = None) -> dict[str, Any]:
    """Deterministic retrieval list for one (possibly multi-field) query.

    Shape: ``{ok, query, results: [{source, title, snippet, score}]}``. Never calls a
    model. An empty or all-whitespace query returns an empty list rather than erroring —
    the widget calls this on every debounced keystroke.
    """
    q = _norm(query)[:MAX_QUERY]
    k = max(1, min(int(k or 5), MAX_K))
    if not q:
        return {"ok": True, "query": "", "results": []}
    fn = _resolve_retrieve(retrieve)
    if fn is None:
        return {"ok": True, "query": q, "results": []}
    try:
        results = list(fn(q, k=k)) or []
    except Exception:
        results = []
    return {"ok": True, "query": q, "results": results}


def pre_gate(query: str, snippets: list[dict[str, Any]]) -> GateResult:
    """Deterministic check BEFORE the model runs (Primitive 2).

    Refuses to call the model on nothing, on an oversized query, or with no retrieved
    context — a summary with nothing to ground on is exactly the hallucination this gate
    exists to prevent.
    """
    q = _norm(query)
    if not q:
        return GateResult(False, reason="empty query", tags=("out_of_scope",))
    if len(q) > MAX_QUERY:
        return GateResult(False, reason="query too long", tags=("out_of_scope",))
    if not snippets:
        return GateResult(False, reason="no retrieved context", tags=("ungrounded",))
    return GateResult(True, tags=("scoped",))


def post_gate(reply: str) -> GateResult:
    """Deterministic check AFTER the model runs (Primitive 2).

    Rejects an empty completion or a bare refusal so the caller can fall back to the
    deterministic offline answer instead of surfacing a blank or a dodge.
    """
    r = _norm(reply)
    if not r:
        return GateResult(False, reason="empty completion", tags=("rejected",))
    low = r.lower()
    if low.startswith(("i cannot", "i can't", "i'm unable", "i am unable",
                       "as an ai", "sorry, i")):
        return GateResult(False, reason="refusal", tags=("escape_hatch",))
    return GateResult(True, tags=("accepted",))


def _build_prompt(query: str, snippets: list[dict[str, Any]]) -> str:
    context = "\n".join(
        f"- [{s.get('title', '')}] {s.get('snippet', '')}" for s in snippets
    ) or "- (no related context found)"
    return (
        "You are an inline copilot inside an OMLi form. The human is typing into a "
        "field; below is the most relevant context retrieved from OMLi's own docs, "
        "artifacts, and code. In ONE sentence (two at most), tell them what is already "
        "known that is relevant to what they are typing, grounded ONLY in the retrieved "
        "context. If nothing is relevant, say so plainly — do not invent detail.\n\n"
        f"FIELD INPUT:\n{query}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        "RELEVANT KNOWLEDGE:"
    )


def _offline(snippets: list[dict[str, Any]]) -> str:
    if not snippets:
        return ""
    top = snippets[0]
    return f"Closest match — “{top.get('title', '')}”: {top.get('snippet', '')}"


def summarize(query: str, k: int = 5, *,
              retrieve: Optional[Retrieve] = None,
              generate: Optional[Generate] = None) -> dict[str, Any]:
    """Retrieve, then one gated grounded summary of what's relevant to the field input.

    Shape: ``{ok, query, summary, source, sources, gate}`` where ``source`` is one of
    ``model`` (gated model reply accepted), ``offline`` (no model / gate rejected —
    deterministic top-snippet fallback), or ``blocked`` (pre-gate refused; no model
    ran). ``gate`` records the pre/post reasons for the audit trail.
    """
    q = _norm(query)[:MAX_QUERY]
    listing = suggest(q, k, retrieve=retrieve)
    snippets = listing["results"]

    pre = pre_gate(q, snippets)
    gate: dict[str, Any] = {"pre": pre.reason or "scoped"}
    if not pre.passed:
        # No context to ground on → return the list, no model call, no invented summary.
        return {"ok": True, "query": q, "summary": _offline(snippets),
                "source": "blocked", "sources": snippets, "gate": gate}

    gen = generate
    if gen is None:
        try:
            from omli.mindmap.expand import _default_generate
            gen = _default_generate()
        except Exception:
            gen = None

    if gen is not None:
        try:
            from omli.models.errors import ModelError
        except Exception:  # pragma: no cover - errors module always present
            ModelError = Exception  # type: ignore[assignment]
        try:
            reply = str(gen(_build_prompt(q, snippets)))
            post = post_gate(reply)
            gate["post"] = post.reason or "accepted"
            if post.passed:
                return {"ok": True, "query": q,
                        "summary": _norm(reply)[:MAX_SUMMARY],
                        "source": "model", "sources": snippets, "gate": gate}
        except ModelError:
            gate["post"] = "model_error"
        except Exception:
            gate["post"] = "model_error"

    return {"ok": True, "query": q, "summary": _offline(snippets),
            "source": "offline", "sources": snippets, "gate": gate}
