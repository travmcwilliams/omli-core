"""Board-aware next-idea recommender for the mind-map canvas.

Where `expand.py` expands a single idea string, this looks at the *whole board*
— the focused node, its neighbours, the existing typed edges — and proposes the
most useful next idea nodes, grounded in OMLi's own corpus and de-duplicated
against what is already on the canvas.

The gate sandwich from `expand.py` is preserved around the single model call:

    pre-call (deterministic): pick anchor, summarize the board, build the dedup
        token set, retrieve grounding snippets
        ->  one model call (injectable `Generate` seam)
    post-call (deterministic): parse, schema/relation/glyph-validate (reused from
        expand), drop anything that restates an existing node, attach to a real
        node id, cap to n; fall back to the offline expansion so the canvas
        never stalls.

v1 suggests new *nodes* only; edge recommendation between existing nodes is a
fast-follow. Each suggestion is:

    {"kind": "node", "text", "relation", "glyph", "icon", "attach_to": <node id>}
"""

from __future__ import annotations

from typing import Any, Optional

from omli.mindmap.expand import (
    _DEFAULT_MODEL,
    Generate,
    _clean_idea,
    _default_generate,
    _extract_json_array,
    _offline_expansion,
)
from omli.mindmap.models import RELATIONS, MindMap, MindNode
from omli.mindmap.retrieve import _tokens, retrieve
from omli.models.errors import ModelError

# Jaccard overlap (over content tokens) at or above this counts as "already on
# the board" — drops verbatim restatements and near-duplicates alike.
_DEDUP_JACCARD = 0.8


def _degree(board: MindMap) -> dict[str, int]:
    deg: dict[str, int] = {n.id: 0 for n in board.nodes}
    for e in board.edges:
        if e.source in deg:
            deg[e.source] += 1
        if e.target in deg:
            deg[e.target] += 1
    return deg


def _pick_anchor(board: MindMap, focus_id: Optional[str]) -> Optional[MindNode]:
    """The node new ideas attach to: the focus if valid, else the most-connected
    node (deterministic tie-break by board order). None for an empty board."""
    by_id = {n.id: n for n in board.nodes}
    if focus_id and focus_id in by_id:
        return by_id[focus_id]
    if not board.nodes:
        return None
    deg = _degree(board)
    # max degree, tie-break by position in the node list (stable / deterministic)
    return max(board.nodes, key=lambda n: (deg.get(n.id, 0), -board.nodes.index(n)))


def _node_label(n: MindNode) -> str:
    """Node text decorated with its glyph and tags, so the model sees a node's
    category and the context/apps the user linked it to."""
    label = n.text
    if n.glyph:
        label += f" [{n.glyph}]"
    if n.tags:
        label += " {" + " ".join("#" + t for t in n.tags) + "}"
    return label


def _board_summary(board: MindMap, anchor: MindNode) -> str:
    by_id = {n.id: n for n in board.nodes}
    lines = [f"FOCUS: {_node_label(anchor)}"]
    others = [n for n in board.nodes if n.id != anchor.id]
    if others:
        lines.append("OTHER IDEAS ON THE BOARD:")
        for n in others[:8]:
            lines.append(f"- {_node_label(n)}")
    if board.edges:
        lines.append("EXISTING CONNECTIONS:")
        for e in board.edges[:8]:
            a, b = by_id.get(e.source), by_id.get(e.target)
            if a and b:
                lines.append(f"- {a.text} —{e.relation}→ {b.text}")
    return "\n".join(lines)


_NUMWORD = {1: "ONE", 2: "TWO", 3: "THREE", 4: "FOUR", 5: "FIVE", 6: "SIX",
            7: "SEVEN", 8: "EIGHT"}


def _build_prompt(board: MindMap, anchor: MindNode, snippets: list[dict[str, Any]],
                  count: int = 3) -> str:
    context = "\n".join(f"- [{s['title']}] {s['snippet']}" for s in snippets) \
        or "- (no related context found in the OMLi corpus)"
    rels = ", ".join(RELATIONS)
    word = _NUMWORD.get(count, str(count))
    return (
        "You are an ideation copilot inside OMLi, a local-first AI platform. The "
        "user is brainstorming on a mind map. Given the current state of their "
        "board and relevant context from OMLi's knowledge base, propose exactly "
        f"{word} distinct, concrete next ideas that move the thinking forward and "
        "do NOT repeat any idea already on the board.\n\n"
        f"BOARD:\n{_board_summary(board, anchor)}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        f"Reply with ONLY a JSON array of {word} objects, each with keys:\n"
        '  "text"     - the new idea, max 8 words\n'
        f'  "relation" - how it relates to the focus, one of: {rels}\n'
        '  "glyph"    - a one-word category (data, risk, goal, task, question, model, metric, concept)\n'
        'Example: [{"text":"Cache embeddings on disk","relation":"dependency","glyph":"data"}]\n'
        "JSON:"
    )


def _is_duplicate(text: str, seen: list[set[str]]) -> bool:
    toks = set(_tokens(text))
    if not toks:
        return False
    for prior in seen:
        if not prior:
            continue
        overlap = len(toks & prior) / len(toks | prior)
        if overlap >= _DEDUP_JACCARD:
            return True
    return False


def _as_suggestion(idea: dict[str, Any], attach_to: str) -> dict[str, Any]:
    return {
        "kind": "node",
        "text": idea["text"],
        "relation": idea["relation"],
        "glyph": idea["glyph"],
        "icon": idea["icon"],
        "attach_to": attach_to,
    }


def recommend(
    board: MindMap,
    focus_id: Optional[str] = None,
    *,
    k: int = 5,
    n: int = 3,
    generate: Optional[Generate] = None,
    model_id: Optional[str] = None,
    root=None,
) -> dict[str, Any]:
    """Recommend up to `n` next idea nodes for `board`.

    `model_id` names the model behind `generate` so a downstream writer can stamp it
    into provenance; it defaults to the built-in local model. It is only meaningful
    when the model path actually runs (`source == "ollama"`).

    Shape: {"suggestions": [{kind, text, relation, glyph, icon, attach_to} ...],
            "retrieved": [{source, title, snippet, score}],
            "source": "ollama" | "offline",
            "model_id": <str>}
    """
    resolved_model = model_id or _DEFAULT_MODEL
    anchor = _pick_anchor(board, focus_id)
    if anchor is None:  # empty board — nothing to anchor a suggestion to
        return {"suggestions": [], "retrieved": [], "source": "offline",
                "model_id": resolved_model}

    # pre-call gate: ground retrieval on the focus + a little board context,
    # and build the token sets we will dedup against (every existing node).
    neighbours = " ".join(nd.text for nd in board.nodes[:6])
    query = (anchor.text + " " + neighbours).strip()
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
        parsed = _extract_json_array(gen(_build_prompt(board, anchor, snippets, n)))
        cleaned = []
        for i, obj in enumerate(parsed):
            c = _clean_idea(obj, rotating[i % len(rotating)])
            if c:
                cleaned.append(c)
        suggestions = _accept(cleaned)
        if len(suggestions) < n:  # top up deterministically rather than under-deliver
            suggestions += _accept(_offline_expansion(anchor.text, snippets, n))
        if suggestions:
            return {"suggestions": suggestions[:n], "retrieved": snippets,
                    "source": "ollama", "model_id": resolved_model}
    except ModelError:
        pass
    except Exception:
        pass

    return {"suggestions": _accept(_offline_expansion(anchor.text, snippets, n)),
            "retrieved": snippets, "source": "offline",
            "model_id": resolved_model}
