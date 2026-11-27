"""Analyze / critique a focused idea against the whole board (sidebar action).

Same gate sandwich as `recommend.py`: pre-call (deterministic) picks the focus
node, summarizes the board and retrieves grounding; ONE model call; post-call
trims and non-empty-checks the result, else falls back to a deterministic offline
critique so the canvas never stalls. The `generate` seam is injectable (the server
passes the registry-resolved brain; tests pass a stub).
"""

from __future__ import annotations

from typing import Any, Optional

from omli.mindmap.expand import Generate, _default_generate
from omli.mindmap.models import MindMap
from omli.mindmap.recommend import _board_summary, _pick_anchor
from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError


def _build_prompt(board: MindMap, anchor: Any, snippets: list[dict[str, Any]]) -> str:
    context = "\n".join(f"- [{s['title']}] {s['snippet']}" for s in snippets) \
        or "- (no related context found in the OMLi corpus)"
    return (
        "You are a rigorous analyst inside OMLi, a local-first AI platform. Critique "
        "the FOCUS idea below in the context of the rest of the board. Be concrete and "
        "specific — no generic advice. Cover, briefly:\n"
        "1) the key assumptions it rests on,\n"
        "2) the biggest risks or failure modes,\n"
        "3) a first-principles take (what is essential vs incidental), and\n"
        "4) the single highest-leverage next step.\n\n"
        f"BOARD:\n{_board_summary(board, anchor)}\n\n"
        f"RETRIEVED OMLi CONTEXT:\n{context}\n\n"
        "Answer in short labelled paragraphs (Assumptions / Risks / First principles / "
        "Next step). No preamble."
    )


def _offline_analysis(anchor: Any, snippets: list[dict[str, Any]]) -> str:
    """Deterministic, model-free critique so the board never stalls."""
    lines = [
        f"Assumptions: '{anchor.text}' assumes its inputs, owner and success metric are "
        "already settled — name each one explicitly before committing.",
        "Risks: the largest risk is an unvalidated assumption or an unowned dependency; "
        "decide what would break this first and guard it.",
        "First principles: separate what is essential to the idea from incidental scope, "
        "and keep only the load-bearing part.",
    ]
    if snippets:
        titles = ", ".join(str(s.get("title", "")) for s in snippets[:2])
        lines.append(f"Grounding: relate it to existing work — {titles}.")
    lines.append("Next step: take the smallest verifiable action that tests the riskiest "
                 "assumption.")
    return "\n".join(lines)


def analyze(
    board: MindMap,
    focus_id: Optional[str] = None,
    *,
    k: int = 5,
    generate: Optional[Generate] = None,
    root=None,
) -> dict[str, Any]:
    """Return a critique of the focused idea.

    Shape: {"analysis": str, "retrieved": [...], "source": "model" | "offline"}.
    """
    anchor = _pick_anchor(board, focus_id)
    if anchor is None:  # empty board — nothing to analyze
        return {"analysis": "", "retrieved": [], "source": "offline"}

    snippets = retrieve(anchor.text, k=k, root=root) if anchor.text else []
    gen = generate or _default_generate()
    try:
        text = (gen(_build_prompt(board, anchor, snippets)) or "").strip()
        if text:
            return {"analysis": text, "retrieved": snippets, "source": "model"}
    except ModelError:
        pass
    except Exception:
        pass
    return {"analysis": _offline_analysis(anchor, snippets), "retrieved": snippets,
            "source": "offline"}
