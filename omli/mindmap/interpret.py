"""Interpret a whole mind-map board — a read-only ambient reading.

On every board change the client asks for an interpretation of the current board
(nodes, edges, shapes, and any images). This is the READ side of the canvas: the
model never mutates the board. Suggestions it returns are surfaced as chips the
human clicks to add, so the LLM is never the last decision-maker (Primitive 2)
and nothing auto-tunes (Primitive 5).

Gate sandwich around the single model call:
  pre : require >=1 node; collect + cap the attached images; ground retrieval on
        the board; build the token sets used to dedup suggestions.
  call: exactly one generate() — the vision seam when the board carries images
        AND a vision seam was provided, otherwise the text seam.
  post: schema-validate the reading, clamp field lengths, drop suggestions that
        duplicate the board. Anything malformed/absent falls back to a
        deterministic offline reading so the panel never stalls.

Pure and synchronous so the routing + gates are unit-testable without HTTP or a
live model: both model calls are injectable seams.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from omli.mindmap.expand import (
    Generate,
    _clean_idea,
    _default_generate,
    _offline_expansion,
)
from omli.mindmap.models import RELATIONS, MindMap, MindNode
from omli.mindmap.recommend import _board_summary, _is_duplicate, _pick_anchor
from omli.mindmap.retrieve import _tokens, retrieve
from omli.models.errors import ModelError

# A vision seam maps (prompt, base64-images) -> completion. `OllamaModel.generate`
# with its optional `images` arg satisfies it; tests inject a stub.
VisionGenerate = Callable[[str, list[str]], str]

# Keep the multimodal payload bounded — the pre-call gate never sends the model
# more than this many images, largest-board-first, so one giant board can't blow
# up the request or the model's context.
_MAX_IMAGES = 4

_DATA_URL_RE = re.compile(r"^data:image/[\w.+-]+;base64,(?P<b64>.+)$", re.S)


def _node_image(node: MindNode) -> Optional[str]:
    """Base64 payload (no data: prefix) for an image node, or None.

    The client stores a downscaled data URL in `meta.src`. Anything that is not a
    well-formed image data URL is ignored — the gate fails closed on bad input
    rather than forwarding junk to the model."""
    if node.kind != "image":
        return None
    src = str((node.meta or {}).get("src", "")).strip()
    m = _DATA_URL_RE.match(src)
    return m.group("b64") if m else None


def _board_images(board: MindMap) -> list[str]:
    """Up to `_MAX_IMAGES` base64 image payloads carried by the board."""
    out: list[str] = []
    for n in board.nodes:
        b64 = _node_image(n)
        if b64:
            out.append(b64)
        if len(out) >= _MAX_IMAGES:
            break
    return out


def _clamp(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text[:limit]


def _clamp_list(value: Any, *, max_items: int, item_limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        s = _clamp(item, item_limit)
        if s:
            out.append(s)
        if len(out) >= max_items:
            break
    return out


def _build_prompt(board: MindMap, anchor: MindNode, snippets: list[dict[str, Any]],
                  image_count: int) -> str:
    context = "\n".join(f"- [{s['title']}] {s['snippet']}" for s in snippets) \
        or "- (no related context found in the OMLi corpus)"
    rels = ", ".join(RELATIONS)
    images_note = (
        f"\n{image_count} image(s) are attached to this board. Read them and factor "
        "what they show into your interpretation.\n"
        if image_count else ""
    )
    return (
        "You are an ideation copilot inside OMLi, a local-first AI platform. The "
        "user is building a mind map. Read the WHOLE board below (ideas, notes, "
        "shapes, connections, and any attached images) and interpret it: what is "
        "this board about, what themes emerge, and what is missing.\n"
        f"{images_note}\n"
        f"BOARD:\n{_board_summary(board, anchor)}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        "Reply with ONLY a JSON object with these keys:\n"
        '  "summary"     - one sentence on what the board is about (max 30 words)\n'
        '  "themes"      - array of up to 4 short theme phrases already present\n'
        '  "gaps"        - array of up to 4 short phrases for what is missing\n'
        '  "suggestions" - array of up to 3 concrete next ideas NOT already on the '
        "board, each an object with keys:\n"
        '        "text" (max 8 words), '
        f'"relation" (one of: {rels}), '
        '"glyph" (one word: data, risk, goal, task, question, model, metric, concept)\n'
        'Example: {"summary":"A plan for offline RAG.","themes":["retrieval"],'
        '"gaps":["eval metric"],"suggestions":[{"text":"Cache embeddings on disk",'
        '"relation":"dependency","glyph":"data"}]}\n'
        "JSON:"
    )


def _extract_json_object(text: str) -> dict[str, Any]:
    """Tolerate prose / code fences around the JSON object."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _accept_suggestions(raw: Any, anchor: MindNode, seen: list[set[str]],
                        n: int) -> list[dict[str, Any]]:
    """Clean, dedup-vs-board, and shape the model's suggestion list."""
    if not isinstance(raw, list):
        return []
    rotating = list(RELATIONS)
    out: list[dict[str, Any]] = []
    for i, obj in enumerate(raw):
        if len(out) >= n:
            break
        cleaned = _clean_idea(obj, rotating[i % len(rotating)])
        if not cleaned or _is_duplicate(cleaned["text"], seen):
            continue
        seen.append(set(_tokens(cleaned["text"])))
        out.append({**cleaned, "kind": "node", "attach_to": anchor.id})
    return out


def _offline_reading(board: MindMap, anchor: MindNode, snippets: list[dict[str, Any]],
                     image_count: int, n: int) -> dict[str, Any]:
    """Deterministic, model-free reading so the panel always shows something."""
    ideas = [nd for nd in board.nodes if nd.kind in ("idea", "generated")]
    glyphs = [nd.glyph for nd in board.nodes if nd.glyph]
    themes: list[str] = []
    for g in glyphs:                      # most-present categories, order-preserving
        if g not in themes:
            themes.append(g)
    parts = [f"{len(ideas)} idea{'s' if len(ideas) != 1 else ''}"]
    if board.edges:
        parts.append(f"{len(board.edges)} connection{'s' if len(board.edges) != 1 else ''}")
    if image_count:
        parts.append(f"{image_count} image{'s' if image_count != 1 else ''}")
    summary = _clamp(
        f"Board centred on \"{anchor.text}\" with " + ", ".join(parts) + ".", 400)
    seen: list[set[str]] = [set(_tokens(nd.text)) for nd in board.nodes]
    suggestions: list[dict[str, Any]] = []
    for idea in _offline_expansion(anchor.text, snippets, count=n + 2):
        if len(suggestions) >= n:
            break
        if _is_duplicate(idea["text"], seen):
            continue
        seen.append(set(_tokens(idea["text"])))
        suggestions.append({**idea, "kind": "node", "attach_to": anchor.id})
    return {
        "summary": summary,
        "themes": themes[:4],
        "gaps": ["define a success metric", "identify the biggest risk"][: 2],
        "suggestions": suggestions,
    }


def interpret_board(
    board: MindMap,
    *,
    k: int = 5,
    n: int = 3,
    generate: Optional[Generate] = None,
    vision_generate: Optional[VisionGenerate] = None,
    root=None,
) -> dict[str, Any]:
    """Return a read-only interpretation of the whole board.

    Shape: {"reading": {"summary", "themes": [...], "gaps": [...],
                        "suggestions": [{kind,text,relation,glyph,icon,attach_to}]},
            "uses_vision": bool, "image_count": int,
            "retrieved": [...], "source": "ollama" | "offline"}
    """
    anchor = _pick_anchor(board, focus_id=None)
    if anchor is None:  # empty board — nothing to read
        return {"reading": {"summary": "", "themes": [], "gaps": [], "suggestions": []},
                "uses_vision": False, "image_count": 0, "retrieved": [], "source": "offline"}

    # pre-call gate: images (capped), grounding retrieval, dedup token sets.
    images = _board_images(board)
    image_count = len(images)
    use_vision = bool(images) and vision_generate is not None
    neighbours = " ".join(nd.text for nd in board.nodes[:6])
    query = (anchor.text + " " + neighbours).strip()
    snippets = retrieve(query, k=k, root=root) if query else []
    seen: list[set[str]] = [set(_tokens(nd.text)) for nd in board.nodes]

    prompt = _build_prompt(board, anchor, snippets, image_count if use_vision else 0)
    try:
        if use_vision:
            completion = vision_generate(prompt, images)  # type: ignore[misc]
        else:
            gen = generate or _default_generate()
            completion = gen(prompt)
        obj = _extract_json_object(completion)
        summary = _clamp(obj.get("summary", ""), 400)
        if summary:                       # a usable model reading — post-gate + return
            reading = {
                "summary": summary,
                "themes": _clamp_list(obj.get("themes"), max_items=4, item_limit=80),
                "gaps": _clamp_list(obj.get("gaps"), max_items=4, item_limit=80),
                "suggestions": _accept_suggestions(obj.get("suggestions"), anchor, seen, n),
            }
            return {"reading": reading, "uses_vision": use_vision,
                    "image_count": image_count, "retrieved": snippets, "source": "ollama"}
    except ModelError:
        pass
    except Exception:
        pass

    return {"reading": _offline_reading(board, anchor, snippets, image_count, n),
            "uses_vision": False, "image_count": image_count,
            "retrieved": snippets, "source": "offline"}
