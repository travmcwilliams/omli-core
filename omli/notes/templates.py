"""Note templates — scaffold consistent structure + a distill field at capture.

Templates are cheap, high-leverage (research: generative processing at capture beats
verbatim). Each template prefills body scaffold, a distill nudge, an optional self-test
cue, and starter tags — the entity stamp is filled by the store, so a template never
sets sensitive fields itself.
"""

from __future__ import annotations

from typing import Any

# name -> scaffold. `body` uses {title} interpolation; distill/cue are prompts to replace.
TEMPLATES: dict[str, dict[str, Any]] = {
    "blank": {
        "label": "Blank note",
        "body": "",
        "distill": "",
        "cue": "",
        "tags": [],
    },
    "evergreen": {
        "label": "Evergreen (atomic concept)",
        "body": "## {title}\n\nState the single idea in one or two sentences.\n\n"
                "Why it matters / where it connects:\n- \n",
        "distill": "In your own words, what is the one idea?",
        "cue": "What is the core claim of this note?",
        "tags": ["evergreen"],
    },
    "literature": {
        "label": "Literature note (from a source)",
        "body": "## {title}\n\nSource: \n\nKey claim in my own words:\n- \n\n"
                "Quote (verbatim, sparingly):\n> \n",
        "distill": "What did the source actually say, restated by me?",
        "cue": "What is the source's main argument?",
        "tags": ["literature"],
    },
    "meeting": {
        "label": "Meeting note",
        "body": "## {title}\n\nAttendees: \nDate: \n\nDecisions:\n- \n\nActions:\n- [ ] \n",
        "distill": "The one decision that matters from this meeting.",
        "cue": "",
        "tags": ["meeting"],
    },
    "decision": {
        "label": "Decision record",
        "body": "## {title}\n\nContext:\n\nOptions considered:\n- \n\nDecision:\n\n"
                "Consequences:\n- \n",
        "distill": "What was decided and why, in one sentence.",
        "cue": "Why was this decision made?",
        "tags": ["decision"],
    },
    "moc": {
        "label": "Map of Content (hub)",
        "body": "## {title}\n\nA hub of related notes.\n\n- \n",
        "distill": "What does this map collect?",
        "cue": "",
        "tags": ["moc"],
    },
}


def template_names() -> list[dict[str, str]]:
    """(name, label) pairs for a picker."""
    return [{"name": n, "label": t["label"]} for n, t in TEMPLATES.items()]


def apply_template(name: str, title: str = "") -> dict[str, Any]:
    """Return prefilled fields for a new note from a template (falls back to blank)."""
    t = TEMPLATES.get(name) or TEMPLATES["blank"]
    body = str(t.get("body", "")).replace("{title}", title or "Untitled")
    return {
        "body": body if title or t.get("body") else "",
        "distill": str(t.get("distill", "")),
        "cue": str(t.get("cue", "")),
        "tags": list(t.get("tags", [])),
        "kind": "moc" if name == "moc" else "note",
    }
