"""Per-node chat: talk to the model while it observes the whole board.

A chat box lives on a focused node. Each turn the model sees the current board (nodes,
their glyphs + tags, the typed connections) plus retrieved OMLi context and the recent
conversation, answers the user, and refreshes its next-idea suggestions — so as the
board changes, the suggestions change with it.

The gate sandwich from recommend.py is preserved around the single model call:

    pre-call (deterministic): pick the focus node, bound the history, summarize the
        board, retrieve grounding, build the dedup token set
        ->  one model call (injectable `Generate` seam)
    post-call (deterministic): parse the JSON object, validate the reply, schema/
        relation/glyph-validate each suggestion (reused from expand), drop anything
        already on the board, cap to n; fall back to an offline reply + expansion so
        the chat never dead-ends.

Conversation history is ephemeral working state held by the client (like the unsaved
draft board); durable state stays in the artifact store via checkpoints. This module
therefore takes the history in and returns the next turn — it persists nothing.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from omli.mindmap.expand import (
    Generate,
    _clean_idea,
    _default_generate,
    _offline_expansion,
)
from omli.mindmap.models import RELATIONS, MindMap
from omli.mindmap.recommend import _as_suggestion, _board_summary, _is_duplicate, _pick_anchor
from omli.mindmap.retrieve import _tokens, retrieve
from omli.models.errors import ModelError

# Bound the conversation we replay into the prompt so a long chat stays cheap and the
# model keeps its eyes on the board rather than drifting on old turns.
_MAX_HISTORY_MSGS = 8
_MAX_MESSAGE_LEN = 1000


def _bound_history(history: Optional[list[dict[str, Any]]]) -> list[dict[str, str]]:
    """Keep the last few well-formed {role, content} messages (deterministic pre-gate)."""
    out: list[dict[str, str]] = []
    for m in history or []:
        if not isinstance(m, dict):
            continue
        role = "assistant" if str(m.get("role")) == "assistant" else "user"
        content = str(m.get("content", "")).strip()
        if content:
            out.append({"role": role, "content": content[:_MAX_MESSAGE_LEN]})
    return out[-_MAX_HISTORY_MSGS:]


def _extract_json_object(text: str) -> dict[str, Any]:
    """Pull the first {...} object out of a model reply (tolerant of code fences/prose)."""
    s = (text or "").strip()
    if s.startswith("```"):
        s = s.strip("`")
    start, end = s.find("{"), s.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("no JSON object in model reply")
    obj = json.loads(s[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("model reply was not a JSON object")
    return obj


def _build_prompt(board, anchor, snippets, history, message) -> str:
    context = "\n".join(f"- [{s['title']}] {s['snippet']}" for s in snippets) \
        or "- (no related context found in the OMLi corpus)"
    convo = "\n".join(
        ("User: " if m["role"] == "user" else "Assistant: ") + m["content"] for m in history
    ) or "- (start of conversation)"
    rels = ", ".join(RELATIONS)
    return (
        "You are an ideation copilot embedded in a node on the user's OMLi mind map (a "
        "local-first AI platform). You can see the whole board below; the user is chatting "
        "with you about the FOCUS node. Answer their message conversationally and concisely "
        "(2-4 sentences), grounded in the board and the retrieved OMLi context. Then propose "
        "up to THREE concrete next ideas that move the thinking forward and do NOT repeat "
        "anything already on the board.\n\n"
        f"BOARD:\n{_board_summary(board, anchor)}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        f"CONVERSATION SO FAR:\n{convo}\n\n"
        f"USER MESSAGE:\n{message}\n\n"
        "Reply with ONLY a JSON object with keys:\n"
        '  "reply"       - your conversational answer (string)\n'
        '  "suggestions" - array of up to 3 objects, each with:\n'
        '       "text"     - the new idea, max 8 words\n'
        f'      "relation" - how it relates to the focus, one of: {rels}\n'
        '       "glyph"    - one-word category (data, risk, goal, task, question, model, metric, concept)\n'
        'Example: {"reply":"Caching would cut latency.","suggestions":'
        '[{"text":"Cache embeddings on disk","relation":"dependency","glyph":"data"}]}\n'
        "JSON:"
    )


def chat_turn(
    board: MindMap,
    focus_id: Optional[str] = None,
    *,
    message: str,
    history: Optional[list[dict[str, Any]]] = None,
    k: int = 5,
    n: int = 3,
    generate: Optional[Generate] = None,
    root=None,
) -> dict[str, Any]:
    """Run one chat turn against the board.

    Shape: {"reply": str, "suggestions": [{kind, text, relation, glyph, icon, attach_to}],
            "retrieved": [{source, title, snippet, score}], "source": "ollama"|"offline"}
    """
    # pre-gate: a message is required (the endpoint maps ValueError -> 400).
    msg = str(message or "").strip()[:_MAX_MESSAGE_LEN]
    if not msg:
        raise ValueError("message required")

    anchor = _pick_anchor(board, focus_id)
    if anchor is None:  # empty board — answer, but nothing to anchor suggestions to
        return {
            "reply": "The board is empty — add an idea node and I'll help you build on it.",
            "suggestions": [], "retrieved": [], "source": "offline",
        }

    bounded = _bound_history(history)
    neighbours = " ".join(nd.text for nd in board.nodes[:6])
    query = (anchor.text + " " + neighbours + " " + msg).strip()
    snippets = retrieve(query, k=k, root=root) if query else []
    seen: list[set[str]] = [set(_tokens(nd.text)) for nd in board.nodes]

    def _accept(ideas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idea in ideas:
            if len(out) >= n:
                break
            if _is_duplicate(idea["text"], seen):
                continue
            seen.append(set(_tokens(idea["text"])))
            out.append(_as_suggestion(idea, anchor.id))
        return out

    gen = generate or _default_generate()
    rotating = list(RELATIONS)
    try:
        obj = _extract_json_object(gen(_build_prompt(board, anchor, snippets, bounded, msg)))
        reply = str(obj.get("reply", "")).strip()
        cleaned = []
        for i, raw in enumerate(obj.get("suggestions", []) or []):
            c = _clean_idea(raw, rotating[i % len(rotating)])
            if c:
                cleaned.append(c)
        suggestions = _accept(cleaned)
        if reply:
            return {"reply": reply, "suggestions": suggestions,
                    "retrieved": snippets, "source": "ollama"}
    except ModelError:
        pass
    except Exception:
        pass

    # offline fallback: never dead-end the chat.
    return {
        "reply": (f"I can see your board around \"{anchor.text}\". I couldn't reach the "
                  "model just now, but here are grounded directions you might take next."),
        "suggestions": _accept(_offline_expansion(anchor.text, snippets)),
        "retrieved": snippets,
        "source": "offline",
    }
