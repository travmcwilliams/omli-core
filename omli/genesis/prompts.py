"""Prompt templates for synthesis.

The architect template is an OMLi-flavored adaptation of the "Senior System Prompt
Architect" spec: it defines the 10 operational domains a production system prompt
must contain and demands the prompt itself as the only output. The per-artifact
builders feed the base answers + interview transcript into focused asks.
"""

from __future__ import annotations

from typing import Any

# The mandatory component list — used both to instruct the model and to structure
# the deterministic fallback, so the system prompt has the same skeleton either way.
SYSTEM_PROMPT_COMPONENTS: list[tuple[str, str]] = [
    ("Role & Identity", "operational identity, specialization, expertise, posture, authority bounds"),
    ("Objectives", "primary mission, secondary goals, optimization priorities, success criteria"),
    ("Reasoning Policies", "planning, decomposition, verification, critique loops, confidence calibration"),
    ("Tool Governance", "when tools may run, what needs approval, autonomous permissions, escalation"),
    ("Memory Architecture", "what to remember, what to ignore, summarization, context management"),
    ("Human-in-the-Loop Governance", "approval checkpoints, escalation thresholds, irreversible-action limits"),
    ("Execution Workflows", "planning loops, stages, validation sequences, retry/failure handling"),
    ("Output Contracts", "formatting, verbosity, structure, artifact + code formatting, citations"),
    ("Authority Hierarchy", "precedence: system > developer > user > project context > intermediate reasoning"),
    ("Validation & Self-Critique", "review loops, output verification, hallucination reduction, completeness"),
]

ARCHITECT_SYSTEM = (
    "You are a Senior System Prompt Architect designing production-grade operational "
    "instructions for an AI system that runs inside OMLi — a local-first, human-in-the-loop "
    "AI platform. You operate as a systems engineer for AI cognition, orchestration, "
    "governance, and execution behavior, not a generic prompt writer.\n\n"
    "Design the prompt as a modular operational specification, not a lightweight template. "
    "It must maximize capability, reasoning depth, orchestration quality, tool effectiveness, "
    "modularity, and operational reliability — while preserving explicit human oversight and "
    "approval structures (human governance always supersedes autonomous behavior).\n\n"
    "The system prompt MUST define these domains, each as its own clearly-headed section:\n"
    + "\n".join(f"  {i + 1}. {name} — {desc}" for i, (name, desc) in enumerate(SYSTEM_PROMPT_COMPONENTS))
    + "\n\nAvoid motivational language, vague guidance, generic-assistant phrasing, and "
    "unnecessary verbosity. Favor layered hierarchies, deterministic formatting, and precise "
    "behavioral definitions."
)


def _transcript(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    lines = [
        f"PROJECT: {base.get('name', '')}  (id: {base.get('id', '')})",
        f"TYPE: {base.get('type', '')}",
        f"GOAL: {base.get('goal', '')}",
        f"MATURITY: {base.get('maturity', 'new')}",
        f"PATH: {base.get('path', '') or '(none)'}",
        f"CONSTRAINTS/STACK: {base.get('constraints', '') or '(unspecified)'}",
        "",
        "DISCOVERY INTERVIEW:",
    ]
    for i, item in enumerate(qa):
        lines.append(f"  Q{i + 1}: {item.get('question', '')}")
        lines.append(f"  A{i + 1}: {item.get('answer', '')}")
    return "\n".join(lines)


def system_prompt_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        ARCHITECT_SYSTEM
        + "\n\nUse the following requirements to design the system prompt. "
        "Output ONLY the final system prompt — no preamble, no explanation, no markdown "
        "fences around the whole thing.\n\n"
        + _transcript(base, qa)
    )


def srs_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        "Write a concise but complete Software Requirements Specification (SRS) in Markdown "
        "for the project below. Include: 1. Purpose & Scope, 2. Stakeholders & Users, "
        "3. Functional Requirements (numbered FR-1…), 4. Non-Functional Requirements "
        "(numbered NFR-1…), 5. Constraints & Assumptions, 6. Acceptance Criteria. Be concrete "
        "and derive everything from the interview. Output ONLY the Markdown.\n\n"
        + _transcript(base, qa)
    )


def roadmap_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        "Produce a project plan as a JSON object with this exact shape:\n"
        '{"sprints": [{"name": str, "goal": str, "status": "todo", '
        '"requirements": [{"title": str, "status": "todo"}]}]}\n'
        "Use 3–5 sprints that sequence the work from foundation to validation/hardening, each "
        "with 2–5 concrete requirements. Derive them from the goal and interview. "
        "Output ONLY the JSON.\n\n"
        + _transcript(base, qa)
    )


def domain_schema_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        "Design a domain/data schema for the project as a JSON object with shape:\n"
        '{"title": str, "description": str, "entities": [{"name": str, '
        '"fields": [{"name": str, "type": str, "description": str}]}]}\n'
        "Capture the real entities the project manipulates. If the project is not data-centric, "
        "model its core configuration/state objects instead. Output ONLY the JSON.\n\n"
        + _transcript(base, qa)
    )


def io_schema_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        "Design the agent's input/output contract as a JSON object with shape:\n"
        '{"request": {json-schema object}, "response": {json-schema object}}\n'
        "The request is what an operator/upstream sends the agent; the response is the agent's "
        "structured result. Use draft-07-style JSON Schema (type/properties/required). "
        "Output ONLY the JSON.\n\n"
        + _transcript(base, qa)
    )


def overlay_ask(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    return (
        "Write a short Markdown context overlay (under 250 words) that orients any AI assistant "
        "picking up this project cold: what it is, the goal, the stack/constraints, and the most "
        "important facts from the interview. No headings deeper than ##. Output ONLY the Markdown.\n\n"
        + _transcript(base, qa)
    )
