"""Grounded RAG chat over OMLi's own corpus — answers questions about a run.

The run-summary card on the Control Room floor carries a small chat box. A
question typed there is answered the same way the mind-map expands an idea:

    retrieve(question)  ->  prompt the local model with the snippets  ->  reply

Retrieval reuses the stdlib TF-IDF index in `omli.mindmap.retrieve` (the hub's
ingested artifacts + docs + CLAUDE.md/README), so the answer is grounded in
OMLi's own knowledge — no embeddings, no new dependency. Generation goes through
the same injectable `OllamaModel.generate` seam, and if no model is reachable we
fall back to a deterministic, snippet-derived answer so the box never dead-ends.
The caller can tell which path ran via the returned `source` field.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError

# A `generate` maps a prompt string to a completion string — `OllamaModel.generate`
# satisfies this, and tests inject a stub.
Generate = Callable[[str], str]

_DEFAULT_MODEL = "llama3.1:8b"
# How many prior turns of the conversation we replay into the prompt.
_MAX_HISTORY = 6


def _chat_timeout_s() -> float | None:
    """$OMLI_CHAT_TIMEOUT_S as a positive finite number of seconds, else None (provider default).

    A slow CPU can need minutes to read the chat prompt; the desktop launcher raises this there."""
    import math
    import os
    try:
        value = float(os.environ.get('OMLI_CHAT_TIMEOUT_S', ''))
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _default_generate() -> Generate:
    import os
    if os.environ.get('OMLI_MINDMAP_MODEL'):
        from pathlib import Path
        from omli.mindmap import brain
        generate = brain.mindmap_generate(
            Path(__file__).resolve().parents[2] / 'packs' / 'backlog' / 'registry.yaml',
            timeout_s=_chat_timeout_s())
        if generate is not None:
            return generate
    from omli.models.ollama import OllamaModel
    return OllamaModel(model=_DEFAULT_MODEL).generate


def _render_history(history: list[dict[str, Any]] | None) -> str:
    if not history:
        return ""
    turns = []
    for turn in history[-_MAX_HISTORY:]:
        role = "User" if str(turn.get("role")) == "user" else "Assistant"
        text = " ".join(str(turn.get("text", "")).split())
        if text:
            turns.append(f"{role}: {text}")
    return "\n".join(turns)


def _render_screen(screen: dict[str, Any] | None) -> str:
    """One line describing the surface + selection the user is currently looking at."""
    if not screen:
        return ""
    surface = str(screen.get("surface", "")).strip()
    if not surface:
        return ""
    selection = str(screen.get("selection") or "").strip()
    sel = f", with “{selection}” selected" if selection else ""
    return f"The user is currently on the “{surface}” screen{sel}."


def _build_prompt(
    question: str,
    snippets: list[dict[str, Any]],
    history: list[dict[str, Any]] | None,
    run_summary: str,
    screen: dict[str, Any] | None = None,
    web_results: list[dict[str, Any]] | None = None,
) -> str:
    context = "\n".join(
        f"- [{s['title']}] {s['snippet']}" for s in snippets
    ) or "- (no related context found in the OMLi corpus)"
    summary = " ".join((run_summary or "").split())[:1200]
    summary_block = f"CURRENT RUN SUMMARY:\n{summary}\n\n" if summary else ""
    screen_line = _render_screen(screen)
    screen_block = f"CURRENT SCREEN:\n{screen_line}\n\n" if screen_line else ""
    web_block = ""
    if web_results:
        from omli.viz.websearch import render_web_context
        rendered = render_web_context(web_results)
        if rendered:
            web_block = (f"WEB SEARCH RESULTS (from an internet search the user "
                         f"asked for — may be used and cited by URL):\n{rendered}\n\n")
    convo = _render_history(history)
    convo_block = f"CONVERSATION SO FAR:\n{convo}\n\n" if convo else ""
    return (
        "You are the OMLi Control Room assistant, embedded in a local-first AI "
        "platform's run dashboard. Answer the user's question about the current "
        "run and the OMLi hub, grounded ONLY in the context below. Be concise "
        "(2-5 sentences), concrete, and honest — if the context does not cover "
        "the answer, say so plainly rather than inventing detail. When the user "
        "says 'this', 'here', or 'the current' something, resolve it against the "
        "CURRENT SCREEN below.\n\n"
        f"{summary_block}"
        f"{screen_block}"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        f"{web_block}"
        f"{convo_block}"
        f"USER QUESTION:\n{question}\n\n"
        "ANSWER:"
    )


def _offline_answer(question: str, snippets: list[dict[str, Any]]) -> str:
    """Deterministic, model-free reply so the chat never dead-ends."""
    if not snippets:
        return (
            "No local model is reachable and I found nothing in the OMLi corpus "
            "for that question. Start Ollama (or ingest more projects) and ask again."
        )
    lead = snippets[0]
    others = ", ".join(s["title"] for s in snippets[1:3])
    tail = f" Related: {others}." if others else ""
    return (
        f"(offline — no model reachable) The most relevant OMLi context is "
        f"“{lead['title']}”: {lead['snippet']}{tail}"
    )


def answer_question(
    question: str,
    *,
    history: list[dict[str, Any]] | None = None,
    run_summary: str = "",
    k: int = 5,
    generate: Optional[Generate] = None,
    root=None,
    screen: dict[str, Any] | None = None,
    web_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Answer a question grounded in OMLi's corpus.

    ``screen`` optionally carries the user's current surface + selection (from the live
    presence roster) so 'this'/'here' references resolve to what they are looking at.
    ``web_results`` optionally carries results of an internet search the user opted into
    (see ``omli.viz.websearch``); they are added to the prompt as a labelled block.

    Shape: {"answer": str,
            "sources": [{source, title, snippet, score}],
            "source": "ollama" | "offline"}
    """
    question = (question or "").strip()
    if not question:
        return {"answer": "", "sources": [], "source": "offline"}

    snippets = retrieve(question, k=k, root=root)
    gen = generate or _default_generate()
    try:
        completion = gen(_build_prompt(question, snippets, history, run_summary, screen,
                                       web_results))
        text = " ".join((completion or "").split())
        if text:
            return {"answer": text, "sources": snippets, "source": "ollama"}
    except ModelError:
        pass
    except Exception:
        pass
    return {"answer": _offline_answer(question, snippets), "sources": snippets,
            "source": "offline"}
