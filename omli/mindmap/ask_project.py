"""Ask a registered project about a focused idea (sidebar action).

This is the lightweight *conversation construct*: ONE gated model turn that answers
on behalf of the chosen project, grounded in that project's OMLi brief (passed in
by the server from the artifact store) plus retrieved context. A full multi-agent
theater debate (`omli.theater`) is a reasonable fast-follow; this is the fast,
synchronous, offline-safe path so a canvas click returns promptly.

Same gate sandwich as the rest of the mind-map: deterministic pre-call (pick the
focus node, retrieve grounding), one injectable model call, deterministic post-call
(non-empty check, else a grounded offline answer).
"""

from __future__ import annotations

from typing import Any, Optional

from omli.mindmap.expand import Generate, _default_generate
from omli.mindmap.models import MindMap
from omli.mindmap.recommend import _pick_anchor
from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError


def _build_prompt(project: str, question: str, brief: Optional[str],
                  snippets: list[dict[str, Any]]) -> str:
    ctx = "\n".join(f"- [{s['title']}] {s['snippet']}" for s in snippets) \
        or "- (no related context found)"
    b = brief or f"(no ingested brief available for {project})"
    return (
        f"You are answering on behalf of the software project '{project}'. An idea was "
        "raised on another team's mind map. Using the project's own context, respond "
        f"concretely: how does '{project}' relate to this idea, what could it contribute "
        "or reuse, and what single cross-project action would you propose?\n\n"
        f"PROJECT CONTEXT:\n{b}\n\n"
        f"RETRIEVED CONTEXT:\n{ctx}\n\n"
        f"IDEA:\n{question or '(untitled idea)'}\n\n"
        "Answer in 3-5 concrete sentences, citing the project by name. No preamble."
    )


def _offline_answer(project: str, question: str, snippets: list[dict[str, Any]]) -> str:
    """Deterministic, model-free answer so the canvas never stalls."""
    base = (f"{project}: on '{question or 'this idea'}', the concrete tie-in is to reuse "
            "shared components and exchange data where the two overlap.")
    if snippets:
        titles = ", ".join(str(s.get("title", "")) for s in snippets[:2])
        base += f" Most relevant here: {titles}."
    base += (" Proposed action: open a thin integration spike that proves one shared "
             "interface end to end.")
    return base


def ask_project(
    board: MindMap,
    project_id: str,
    focus_id: Optional[str] = None,
    *,
    k: int = 5,
    generate: Optional[Generate] = None,
    root=None,
    brief: Optional[str] = None,
) -> dict[str, Any]:
    """Return the project's answer to the focused idea.

    Shape: {"answer": str, "retrieved": [...], "source": "model" | "offline"}.
    """
    project_id = (project_id or "").strip()
    if not project_id:
        return {"answer": "", "retrieved": [], "source": "offline", "error": "project required"}

    anchor = _pick_anchor(board, focus_id)
    question = anchor.text if anchor else ""
    seed = question or project_id
    snippets = retrieve(seed, k=k, root=root) if seed else []

    gen = generate or _default_generate()
    try:
        text = (gen(_build_prompt(project_id, question, brief, snippets)) or "").strip()
        if text:
            return {"answer": text, "retrieved": snippets, "source": "model"}
    except ModelError:
        pass
    except Exception:
        pass
    return {"answer": _offline_answer(project_id, question, snippets),
            "retrieved": snippets, "source": "offline"}
