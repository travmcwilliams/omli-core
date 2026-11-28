"""Expand one idea into three related ideas, grounded in OMLi's corpus.

Pipeline for a click-to-expand:
    retrieve(idea)  ->  prompt the local model  ->  parse 3 ideas  ->  attach icons

The model call goes through the existing `OllamaModel.generate` seam (stdlib
urllib, injectable transport, typed errors). If no model is reachable — or it
returns unparseable text — we fall back to a deterministic offline expansion
derived from the retrieved snippets, so the canvas always advances. The caller
can tell which path ran via the returned `source` field.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from omli.mindmap.icon import icon_for
from omli.mindmap.models import RELATIONS
from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError

# A `generate` is anything that maps a prompt string to a completion string —
# `OllamaModel.generate` satisfies this, and tests can inject a stub.
Generate = Callable[[str], str]

_DEFAULT_MODEL = "llama3.1:8b"
_RELATION_SET = set(RELATIONS)


def _default_generate() -> Generate:
    import os
    if os.environ.get('OMLI_MINDMAP_MODEL'):
        from pathlib import Path
        from omli.mindmap.brain import mindmap_generate
        generate = mindmap_generate(Path(__file__).resolve().parents[2] / 'packs' / 'backlog' / 'registry.yaml')
        if generate is not None:
            return generate
    from omli.models.ollama import OllamaModel
    return OllamaModel(model=_DEFAULT_MODEL).generate


def _build_prompt(idea: str, snippets: list[dict[str, Any]]) -> str:
    context = "\n".join(
        f"- [{s['title']}] {s['snippet']}" for s in snippets
    ) or "- (no related context found in the OMLi corpus)"
    rels = ", ".join(RELATIONS)
    return (
        "You are an ideation copilot inside OMLi, a local-first AI platform. "
        "The user is brainstorming on a mind map. Given their current idea and "
        "relevant context retrieved from OMLi's own knowledge base, propose "
        "exactly THREE distinct, concrete related ideas that move the thinking "
        "forward (a next step, a dependency, a risk, an adjacent concept).\n\n"
        f"CURRENT IDEA:\n{idea}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        "Reply with ONLY a JSON array of three objects, each with keys:\n"
        '  "text"     - the related idea, max 8 words\n'
        f'  "relation" - one of: {rels}\n'
        '  "glyph"    - a one-word category (data, risk, goal, task, question, model, metric, concept)\n'
        'Example: [{"text":"Cache embeddings on disk","relation":"dependency","glyph":"data"}]\n'
        "JSON:"
    )


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    # tolerate prose around the JSON, code fences, etc.
    fenced = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\[.*\]", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _clean_idea(obj: Any, fallback_relation: str) -> Optional[dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    text = " ".join(str(obj.get("text", "")).split()).strip()
    if not text:
        return None
    relation = str(obj.get("relation", "")).strip().lower()
    if relation not in _RELATION_SET:
        relation = fallback_relation
    glyph = str(obj.get("glyph", "")).strip().lower()[:16]
    return {
        "text": text[:120],
        "relation": relation,
        "glyph": glyph,
        "icon": icon_for(text, glyph),
    }


def _offline_expansion(idea: str, snippets: list[dict[str, Any]],
                       count: int = 3) -> list[dict[str, Any]]:
    """Deterministic, model-free suggestions so the board never stalls.

    Uses retrieved corpus titles when available (a real grounded association),
    then fills with generic next-step prompts keyed to the idea text. Produces up
    to `count` ideas so the caller can top up to its target.
    """
    count = max(1, int(count))
    ideas: list[dict[str, Any]] = []
    for s in snippets[: max(2, count - 2)]:
        title = s.get("title") or "related work"
        ideas.append({"text": f"Relate to {title}", "relation": "context", "glyph": "source"})
    templates = [
        (f"Define success metric for: {idea}", "dependency", "metric"),
        (f"Biggest risk in {idea}", "contradiction", "risk"),
        (f"First concrete step for {idea}", "elaboration", "task"),
        (f"Who/what depends on {idea}", "dependency", "concept"),
        (f"Validate assumptions behind {idea}", "elaboration", "question"),
        (f"Simplest version of {idea}", "association", "goal"),
    ]
    for text, relation, glyph in templates:
        if len(ideas) >= count:
            break
        ideas.append({"text": text[:120], "relation": relation, "glyph": glyph})
    out: list[dict[str, Any]] = []
    for obj in ideas[:count]:
        obj["icon"] = icon_for(obj["text"], obj["glyph"])
        out.append(obj)
    return out


def expand_idea(
    idea: str,
    *,
    k: int = 5,
    generate: Optional[Generate] = None,
    root=None,
) -> dict[str, Any]:
    """Return three related ideas plus the corpus snippets that grounded them.

    Shape: {"ideas": [{text, relation, glyph, icon} x3],
            "retrieved": [{source, title, snippet, score}],
            "source": "ollama" | "offline"}
    """
    idea = (idea or "").strip()
    snippets = retrieve(idea, k=k, root=root) if idea else []
    if not idea:
        return {"ideas": [], "retrieved": [], "source": "offline"}

    gen = generate or _default_generate()
    rotating = list(RELATIONS)
    try:
        completion = gen(_build_prompt(idea, snippets))
        parsed = _extract_json_array(completion)
        cleaned = []
        for i, obj in enumerate(parsed):
            c = _clean_idea(obj, rotating[i % len(rotating)])
            if c:
                cleaned.append(c)
        if len(cleaned) >= 3:
            return {"ideas": cleaned[:3], "retrieved": snippets, "source": "ollama"}
        # partial / malformed -> top up deterministically rather than failing
        if cleaned:
            filler = _offline_expansion(idea, snippets)
            for f in filler:
                if len(cleaned) >= 3:
                    break
                cleaned.append(f)
            return {"ideas": cleaned[:3], "retrieved": snippets, "source": "ollama"}
    except ModelError:
        pass
    except Exception:
        pass
    return {"ideas": _offline_expansion(idea, snippets), "retrieved": snippets,
            "source": "offline"}
