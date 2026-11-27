"""Genesis — the project creation center.

Turns a short intake (5 base questions + a model-guided 10-question interview)
into a full *agent context profile for assignment*: a base system prompt, a hub
context overlay, a plan-of-record roadmap, an SRS, a domain schema + agent I/O
contract, and a seeded mind-map board — all written into OMLi's real slots.

Everything degrades offline: if no model is reachable, deterministic templates
keep the wizard moving and still produce a complete, valid bundle.
"""

from __future__ import annotations

from omli.genesis.model import ModelChoice, choose_model, get_generate
from omli.genesis.questions import (
    ARCHETYPES,
    BASE_QUESTIONS,
    derive_id,
    next_question,
)
from omli.genesis.synth import Bundle, synthesize
from omli.genesis.write import WriteResult, project_exists, write_bundle

__all__ = [
    "ARCHETYPES",
    "BASE_QUESTIONS",
    "Bundle",
    "ModelChoice",
    "WriteResult",
    "choose_model",
    "derive_id",
    "get_generate",
    "next_question",
    "project_exists",
    "synthesize",
    "write_bundle",
]
