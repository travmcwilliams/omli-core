"""Chat-interview auto-designer: an idea + a short interview -> a starter board.

Two pure, injectable functions (same ``Generate = Callable[[str], str]`` seam and
offline-fallback contract as the rest of the mind-map module, so nothing stalls
when Ollama is down):

    interview_next(idea, answers)  -> the next of ~3 short questions, or done
    auto_design(idea, answers)     -> {"mode": "ladder"|"mindmap", "board": {...}}

``auto_design`` infers the mode from the user's intent (retrieval/agent/data talk
=> a RAG ladder; brainstorming => an idea mind map) and returns a full board dict
the canvas can load directly. It leans on existing builders — genesis's
``_build_mindmap`` for the idea board and the RAG-ladder validator for the
pipeline — rather than reinventing them.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Callable, Optional

from omli.mindmap.icon import icon_for
from omli.mindmap.models import FLOW, RELATIONS

Generate = Callable[[str], str]

# A short interview — three decision-critical gaps, mirroring genesis's adaptive
# interview but capped tight (the point is to START a board, not fully spec it).
INTERVIEW_TOTAL = 3
_FALLBACK_QUESTIONS: list[dict[str, str]] = [
    {"question": "What outcome or goal do you want this to achieve?",
     "why": "anchors the whole board on a concrete target"},
    {"question": "What data, sources, or projects should it draw on?",
     "why": "decides whether this is a retrieval pipeline or a concept map"},
    {"question": "What should the final output look like?",
     "why": "sets the terminal step / the shape of success"},
]

# Intent keywords that tip auto-design toward a RAG pipeline ladder.
_LADDER_HINTS = (
    "rag", "retriev", "retrieval", "agent", "corpus", "index", "pipeline",
    "embed", "vector", "ground", "knowledge base", "knowledgebase", "llm",
    "search", "document", "chatbot", "question answering", "q&a", "context",
)


def _extract_json_object(text: str) -> dict[str, Any]:
    """Tolerant single-object JSON extraction (mirrors expand._extract_json_array)."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text or "", re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _slug(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return (s or "board")[:60]


# --------------------------------------------------------------------------- #
# the short interview
# --------------------------------------------------------------------------- #
def _interview_prompt(idea: str, answers: list[dict[str, str]]) -> str:
    asked = "\n".join(f"  Q{i+1}: {a.get('question','')}\n     A: {a.get('answer','')}"
                      for i, a in enumerate(answers)) or "  (none yet)"
    nxt = len(answers) + 1
    return (
        "You are helping a user turn an idea into a starter board on a mind-map "
        "canvas (which can be a RAG pipeline or a concept map). Ask the SINGLE next "
        "most useful question to design it well.\n\n"
        f"IDEA:\n{idea}\n\nINTERVIEW SO FAR (target {INTERVIEW_TOTAL}):\n{asked}\n\n"
        f"Ask question #{nxt}. Do not repeat a topic already covered. Reply with ONLY "
        'a JSON object: {"question": "...", "why": "one short clause"}.'
    )


def interview_next(idea: str, answers: list[dict[str, str]],
                   *, generate: Optional[Generate] = None) -> dict[str, Any]:
    """The next short interview question, or ``{"done": True}`` after ~3 answers."""
    answers = answers or []
    index = len(answers)
    if index >= INTERVIEW_TOTAL:
        return {"done": True, "index": index, "total": INTERVIEW_TOTAL}

    q: Optional[dict[str, str]] = None
    source = "template"
    if generate is not None:
        try:
            obj = _extract_json_object(generate(_interview_prompt(idea, answers)))
            text = " ".join(str(obj.get("question", "")).split()).strip()
            if text:
                q = {"question": text[:200],
                     "why": " ".join(str(obj.get("why", "")).split())[:120]}
                source = "model"
        except Exception:
            q = None
    if q is None:
        q = _FALLBACK_QUESTIONS[index]

    return {"done": False, "index": index, "number": index + 1,
            "total": INTERVIEW_TOTAL, "question": q["question"],
            "why": q.get("why", ""), "source": source}


# --------------------------------------------------------------------------- #
# mode inference
# --------------------------------------------------------------------------- #
def _corpus_text(idea: str, answers: list[dict[str, str]]) -> str:
    return " ".join([idea] + [a.get("answer", "") for a in (answers or [])]).lower()


def _heuristic_mode(idea: str, answers: list[dict[str, str]]) -> str:
    text = _corpus_text(idea, answers)
    return "ladder" if any(h in text for h in _LADDER_HINTS) else "mindmap"


def _infer_mode(idea: str, answers: list[dict[str, str]],
                generate: Optional[Generate]) -> tuple[str, str]:
    """(mode, source) — ask the model, else fall back to the keyword heuristic."""
    if generate is not None:
        try:
            prompt = (
                "Classify whether this idea is best started as a RAG data/retrieval "
                "PIPELINE or as a brainstorming concept MIND MAP.\n\n"
                f"IDEA: {idea}\n"
                + "\n".join(f"- {a.get('answer','')}" for a in (answers or [])) +
                '\n\nReply with ONLY one word: "ladder" or "mindmap".')
            word = (generate(prompt) or "").strip().lower()
            if "ladder" in word or "pipeline" in word:
                return "ladder", "model"
            if "mindmap" in word or "mind map" in word or "concept" in word:
                return "mindmap", "model"
        except Exception:
            pass
    return _heuristic_mode(idea, answers), "offline"


# --------------------------------------------------------------------------- #
# board builders
# --------------------------------------------------------------------------- #
def _mindmap_board(idea: str, answers: list[dict[str, str]],
                   generate: Optional[Generate]) -> tuple[dict[str, Any], str]:
    """A concept board centered on the idea; genesis builds the deterministic core,
    an available model expands the goal with a few related ideas."""
    from omli.genesis.synth import _build_mindmap
    base = {"id": _slug(idea), "name": idea[:60] or "Idea", "goal": idea,
            "type": "", "constraints": ""}
    qa = [{"question": a.get("question", ""), "answer": a.get("answer", "")}
          for a in (answers or []) if a.get("answer")]
    board = _build_mindmap(base, qa)
    source = "offline"

    if generate is not None:
        try:
            from omli.mindmap.expand import expand_idea
            out = expand_idea(idea, generate=generate)
            if out.get("source") == "ollama" and out.get("ideas"):
                source = "model"
                gx, gy = 0.0, 0.0
                for i, sug in enumerate(out["ideas"]):
                    nid = f"ai{i}"
                    ang = (-0.5 + i * 0.6)
                    board["nodes"].append({
                        "id": nid, "text": sug["text"], "kind": "generated",
                        "glyph": sug.get("glyph", ""), "icon": sug.get("icon", {}),
                        "x": round(gx + math.cos(ang) * 170, 1),
                        "y": round(gy + 190 + math.sin(ang) * 40, 1)})
                    board["edges"].append({"id": f"eai{i}", "source": "goal",
                                           "target": nid,
                                           "relation": sug.get("relation", "elaboration")})
        except Exception:
            pass
    return board, source


_LADDER_STEPS = [
    ("src", "source", "Source"),
    ("ret", "retriever", "Retrieve"),
    ("agt", "agent", "Agent"),
    ("out", "output", "Answer"),
]


def _ladder_board(idea: str, answers: list[dict[str, str]],
                  project: Optional[dict[str, Any]],
                  generate: Optional[Generate]) -> tuple[dict[str, Any], str]:
    """A vertical waterfall RAG ladder, pre-bound to the chosen project and seeded
    with the idea as the retrieval query. Deterministic + always valid."""
    # bind the agent rung to the default catalog model so the ladder runs as-is
    agent_ref: dict[str, Any] = {}
    try:
        from omli.mindmap.rag_ladder import list_catalog
        agents = list_catalog().get("agents") or []
        if agents:
            a0 = agents[0]
            agent_ref = {"model_id": a0["id"], "serving_tag": a0.get("serving_tag"),
                         "endpoint": a0.get("endpoint")}
    except Exception:
        agent_ref = {}

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    prev: Optional[str] = None
    for i, (nid, kind, label) in enumerate(_LADDER_STEPS):
        meta: dict[str, Any] = {}
        text = label
        if kind == "source" and project:
            meta = {"catalog_ref": {"name": project["name"], "path": project["path"]}}
            text = project["name"]
        elif kind == "retriever":
            meta = {"params": {"k": 5, "query": idea[:120]}}
        elif kind == "agent" and agent_ref:
            meta = {"catalog_ref": agent_ref}
        nodes.append({"id": nid, "text": text, "kind": kind,
                      "x": 0.0, "y": float(i * 160), "meta": meta,
                      "icon": icon_for(text, kind)})
        if prev is not None:
            edges.append({"id": f"e{i}", "source": prev, "target": nid,
                          "relation": FLOW})
        prev = nid
    board = {"id": _slug(idea) + "-rag", "name": (idea[:50] or "RAG pipeline"),
             "version": 1, "notes": f"Auto-designed RAG ladder for: {idea}",
             "nodes": nodes, "edges": edges}
    return board, "offline"


def auto_design(idea: str, answers: Optional[list[dict[str, str]]] = None, *,
                project: Optional[dict[str, Any]] = None,
                generate: Optional[Generate] = None,
                retrieve_fn: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    """Turn an idea (+ short interview answers) into a starter board.

    Shape: {"ok", "mode": "ladder"|"mindmap", "board": {...}, "source",
            "valid"?, "errors"?}. Never raises — always returns a placeable board.
    """
    idea = (idea or "").strip()
    answers = answers or []
    if not idea:
        return {"ok": False, "error": "idea required", "mode": "mindmap",
                "board": {"id": "empty", "name": "", "version": 1,
                          "nodes": [], "edges": []}, "source": "offline"}

    mode, mode_src = _infer_mode(idea, answers, generate)
    if mode == "ladder":
        board, bsrc = _ladder_board(idea, answers, project, generate)
        result: dict[str, Any] = {"ok": True, "mode": "ladder", "board": board}
        try:
            from omli.mindmap.models import MindMap
            from omli.mindmap.rag_ladder import validate_ladder
            v = validate_ladder(MindMap.from_dict(board))
            result["valid"] = v["ok"]
            result["errors"] = v["errors"]
        except Exception:
            pass
    else:
        board, bsrc = _mindmap_board(idea, answers, generate)
        result = {"ok": True, "mode": "mindmap", "board": board}

    result["source"] = "model" if (mode_src == "model" or bsrc == "model") else "offline"
    return result
