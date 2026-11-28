"""Render a finished mind map into a Claude-ready spec/prompt.

The export is a structured handoff: the ideas, their typed relationships, and
any custom notes, framed so Claude Code can pick the session up and turn it into
an implementation spec. This is the string handed to `claude "<prompt>"` when
the user clicks "Open in Claude".
"""

from __future__ import annotations

from omli.mindmap.models import MindMap, MindNode

_REL_PHRASE = {
    "association": "is associated with",
    "context": "provides context for",
    "dependency": "depends on",
    "elaboration": "elaborates",
    "contradiction": "is in tension with",
}


def _label(node: MindNode) -> str:
    txt = node.text.strip() or "(untitled)"
    return txt if len(txt) <= 80 else txt[:79] + "…"


def build_spec(graph: MindMap) -> str:
    by_id = {n.id: n for n in graph.nodes}
    ideas = [n for n in graph.nodes if n.kind in ("idea", "generated")]
    notes = [n for n in graph.nodes if n.kind == "note"]

    lines: list[str] = []
    lines.append(
        f"I built a brainstorming mind map in OMLi titled \"{graph.name}\". "
        "Pick up this thinking and turn it into a concrete implementation spec "
        "(goals, approach, key components, open questions, and a first set of "
        "tasks). Here is the full board.\n"
    )

    lines.append(f"## Ideas ({len(ideas)})")
    if ideas:
        for n in ideas:
            tag = "★" if n.kind == "idea" else "·"
            cat = f" [{n.glyph}]" if n.glyph else ""
            labels = f" {{{', '.join(n.tags)}}}" if n.tags else ""
            lines.append(f"{tag} {_label(n)}{cat}{labels}")
    else:
        lines.append("(none)")
    lines.append("")

    lines.append(f"## Relationships ({len(graph.edges)})")
    if graph.edges:
        for e in graph.edges:
            a, b = by_id.get(e.source), by_id.get(e.target)
            if not a or not b:
                continue
            phrase = _REL_PHRASE.get(e.relation, e.relation)
            extra = f" — {e.label}" if e.label else ""
            lines.append(f"- \"{_label(a)}\" {phrase} \"{_label(b)}\"{extra}")
    else:
        lines.append("(none specified)")
    lines.append("")

    if notes:
        lines.append(f"## Notes ({len(notes)})")
        for n in notes:
            lines.append(f"- {n.text.strip()}")
        lines.append("")

    if graph.notes.strip():
        lines.append("## Board notes")
        lines.append(graph.notes.strip())
        lines.append("")

    # If the board carries a RAG pipeline ladder, hand it off too. Lazy import
    # avoids a module cycle (rag_ladder imports models, not spec).
    from omli.mindmap.rag_ladder import ladder_spec_section
    ladder = ladder_spec_section(graph)
    if ladder:
        lines.append(ladder)
        lines.append("")

    lines.append(
        "Please synthesize the above into a clear spec. Group related ideas, "
        "resolve or surface the contradictions, respect the stated dependencies, "
        "and end with a short prioritized task list."
    )
    return "\n".join(lines)
