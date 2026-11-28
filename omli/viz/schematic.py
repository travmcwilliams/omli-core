"""Model-generated schematics — have OMLi's local model draw a project's internals.

Given a project directory and a VIEW, it selects the most relevant real source files
(reusing :func:`omli.viz.codereader.select_files`), builds a view-specific prompt that
asks the registry-resolved local model to emit ONLY a Mermaid diagram, calls the model,
and strips any code fences so the result drops straight into Mermaid.js.

Three views are supported:

    flow  — internal workflow / component flowchart (the "how it works" schematic)
    sv1   — DoDAF SV-1, Systems Interface Description
    sv4   — DoDAF SV-4, Systems Functionality Flow

Generic and domain-free: it knows nothing about any vertical — it only reads the caller's
source and the view config below. Read-only over the filesystem.
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from omli.viz.codereader import _local_model, select_files

# A view config drives both which source to favour (query) and what the model is asked to
# draw. Every view renders to a Mermaid `flowchart`, so one renderer handles all of them.
VIEWS: dict[str, dict[str, str]] = {
    "flow": {
        "label": "Workflow",
        "query": "",  # blank → the meatiest modules (the real entry points / engine)
        "instruction": (
            "Draw the INTERNAL WORKFLOW of this software as a Mermaid `flowchart TD`. "
            "Show the real components/modules as nodes and the flow of control and data "
            "between them as arrows (entry points, core engine/services, data stores, "
            "and outputs). Label edges with what passes between steps when it is clear "
            "from the code. Aim for 6-14 nodes — enough to be faithful, not exhaustive."
        ),
    },
    "sv1": {
        "label": "SV-1 · Systems Interface Description",
        "query": "api server client interface endpoint route adapter",
        "instruction": (
            "Produce a DoDAF SV-1 (Systems Interface Description) as a Mermaid "
            "`flowchart LR`. Treat each major subsystem/service as a system node and draw "
            "the INTERFACES between them as labelled edges (the protocol, API, or data "
            "exchanged, e.g. HTTP/JSON, file, function call). Group a system and its "
            "internal parts with `subgraph` blocks where it clarifies the boundaries. "
            "Focus on system boundaries and the interfaces that cross them."
        ),
    },
    "sv4": {
        "label": "SV-4 · Systems Functionality Flow",
        "query": "pipeline stage step process run handler workflow orchestrate",
        "instruction": (
            "Produce a DoDAF SV-4 (Systems Functionality Flow) as a Mermaid "
            "`flowchart TD`. Decompose the system into its FUNCTIONS (the activities it "
            "performs) and show how data/control flows from one function to the next, "
            "from input through processing to output. Nodes are functions (verb phrases); "
            "edges are the data or trigger that flows between them."
        ),
    },
}

DEFAULT_VIEW = "flow"

# Mermaid diagram openers — used to discard any prose the model emits before the diagram.
_MERMAID_OPENERS = (
    "flowchart", "graph", "sequencediagram", "classdiagram", "statediagram",
    "erdiagram", "journey", "gantt", "mindmap", "timeline", "gitgraph",
)


def resolve_view(view: Optional[str]) -> str:
    """Normalise a requested view id to a known one (falls back to the default)."""
    key = str(view or "").strip().lower()
    return key if key in VIEWS else DEFAULT_VIEW


def build_prompt(view: str, files: list[tuple[str, str]]) -> str:
    """Assemble the view-specific prompt around the selected source files."""
    cfg = VIEWS[resolve_view(view)]
    blob = "\n\n".join(f"===== FILE: {p} =====\n{t}" for p, t in files)
    return (
        "You are a systems architect reading the ACTUAL source below from a software "
        "project. " + cfg["instruction"] + "\n\n"
        "Rules:\n"
        "- Output ONLY the Mermaid diagram. No prose, no explanation, no code fences.\n"
        "- Start your reply with the diagram declaration line (e.g. `flowchart TD`).\n"
        "- Use short, readable node labels; quote labels that contain spaces or punctuation.\n"
        "- Base the diagram strictly on the code shown — do NOT invent components.\n\n"
        + blob + "\n"
    )


def extract_mermaid(text: str) -> str:
    """Pull a clean Mermaid diagram out of a model reply.

    Strips Markdown code fences (``` or ```mermaid) and any leading prose before the
    first real diagram declaration. Returns the trimmed diagram text (possibly empty).
    """
    if not text:
        return ""
    s = text.strip()

    # Prefer the contents of a fenced block if a complete one is present.
    fenced = False
    fence = re.search(r"```(?:mermaid)?\s*\n(.*?)```", s, re.DOTALL | re.IGNORECASE)
    if fence:
        s, fenced = fence.group(1).strip(), True
    else:
        # No closing fence — drop a leading ```mermaid / ``` opener if present.
        s = re.sub(r"^```(?:mermaid)?\s*", "", s, flags=re.IGNORECASE).strip()
        s = re.sub(r"```\s*$", "", s).strip()

    # Keep from the first diagram declaration line on (discard any leading prose).
    lines = s.splitlines()
    for i, line in enumerate(lines):
        head = line.strip().lower()
        if any(head == op or head.startswith(op + " ") for op in _MERMAID_OPENERS):
            return "\n".join(lines[i:]).strip()

    # No recognizable opener: trust a fenced block's contents, else it's just prose.
    return s if fenced else ""


def _ollama_generate(entry, prompt: str) -> str:
    """POST one generate call via the shared ollama payload/transport (TTMC S6)."""
    from omli.models.ollama import generate_completion
    text, _data = generate_completion(entry, prompt, temperature=0.2, timeout_s=600)
    return text


def generate_schematic(project_dir: str | Path, view: str = DEFAULT_VIEW, *,
                       generate: Optional[Callable[[str], str]] = None) -> dict:
    """Select source, ask the local model for a Mermaid diagram, return it.

    ``generate`` lets callers (and tests) inject the model call: a callable taking the
    prompt and returning raw model text. When omitted, the registry-resolved local model
    is used over HTTP.
    """
    view = resolve_view(view)
    files = select_files(project_dir, VIEWS[view]["query"])
    if not files:
        return {"ok": False, "view": view, "error": "no source files matched"}

    model_label = "(injected)"
    if generate is None:
        entry = _local_model()
        if entry is None:
            return {"ok": False, "view": view, "error": "no local model registered"}
        model_label = entry.serving_tag
        generate = lambda p: _ollama_generate(entry, p)  # noqa: E731

    prompt = build_prompt(view, files)
    try:
        raw = generate(prompt)
    except Exception as exc:  # noqa: BLE001 — surface as data, never crash the page
        return {"ok": False, "view": view, "error": f"local model unavailable: {exc}"}

    mermaid = extract_mermaid(raw)
    if not mermaid:
        return {"ok": False, "view": view, "error": "model returned no diagram",
                "model": model_label, "files": [p for p, _ in files]}
    return {
        "ok": True,
        "view": view,
        "mermaid": mermaid,
        "files": [p for p, _ in files],
        "chars": sum(len(t) for _, t in files),
        "model": model_label,
    }
