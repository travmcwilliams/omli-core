"""Model-engine selection for roadmap-flavored authoring — one shared resolver.

Extracted from the roadmap CLI so other callers (the intake-backlog builder, routes)
select engines identically. Engines: ``offline`` (deterministic path, no model),
``claude`` (force the Claude CLI), ``local`` (never escalates), ``auto`` (escalates to
the Claude CLI when present — authoring is open-ended).
"""

from __future__ import annotations

from typing import Callable, Optional

Generate = Callable[[str], str]

ENGINES = ("auto", "claude", "local", "offline")


def resolve_generate(engine: str, purpose: str) -> tuple[Optional[Generate], str]:
    """(generate|None, label) for an authoring call. None -> deterministic fallback path."""
    from omli.genesis.model import ModelChoice, choose_model, get_generate
    if engine == "offline":
        return None, "offline"
    if engine == "claude":
        choice = ModelChoice("claude", "claude-cli", True,
                             "requested via engine=claude", True)
    elif engine == "local":
        choice = choose_model({"goal": "", "type": ""})       # never escalates
    else:  # auto
        choice = choose_model({"goal": purpose, "type": "research"})
    return get_generate(choice), f"{choice.adapter}:{choice.model_id}"
