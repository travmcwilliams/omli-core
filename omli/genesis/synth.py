"""Synthesize the genesis bundle from the intake answers.

Each artifact is produced by the chosen model when one is reachable, and by a
deterministic builder otherwise — so an offline run still yields a complete, valid
bundle (a structured system prompt, overlay, roadmap, SRS, two schemas, and a
seeded mind-map board). The mind map is always built structurally (no model).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import yaml

from omli.genesis import prompts
from omli.genesis.questions import archetype
from omli.models.errors import ModelError

Generate = Callable[[str], str]

_ROLE_BY_TYPE = {
    "research": "research", "product": "product", "library": "service",
    "data-ml": "service", "agent": "service", "infra": "platform",
}
_VALID_STATUS = {"todo", "doing", "done", "blocked", "wontdo"}


@dataclass
class Bundle:
    meta: dict[str, Any]
    system_prompt: str
    overlay: str
    roadmap: dict[str, Any]
    srs: str
    domain_schema: dict[str, Any]
    io_schema: dict[str, Any]
    mindmap: dict[str, Any]
    qa: list[dict[str, str]] = field(default_factory=list)

    def to_view(self) -> dict[str, Any]:
        """Serialize to the editor-friendly payload the page renders and posts back."""
        return {
            "meta": self.meta,
            "system_prompt": self.system_prompt,
            "overlay": self.overlay,
            "roadmap_yaml": yaml.safe_dump(self.roadmap, sort_keys=False, allow_unicode=True),
            "srs": self.srs,
            "domain_schema_json": json.dumps(self.domain_schema, indent=2),
            "io_schema_json": json.dumps(self.io_schema, indent=2),
            "mindmap": self.mindmap,
            "qa": self.qa,
        }


# --------------------------------------------------------------------------- #
# model helpers
# --------------------------------------------------------------------------- #
def _extract_json(text: str) -> Optional[Any]:
    m = re.search(r"[\[{].*[\]}]", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def _gen_text(generate: Optional[Generate], prompt: str) -> Optional[str]:
    if generate is None:
        return None
    try:
        out = generate(prompt)
    except ModelError:
        return None
    except Exception:
        return None
    out = (out or "").strip()
    # strip a wrapping ``` fence if the model added one
    out = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", out).strip()
    return out or None


def _gen_json(generate: Optional[Generate], prompt: str) -> Optional[Any]:
    if generate is None:
        return None
    try:
        return _extract_json(generate(prompt))
    except ModelError:
        return None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# deterministic fallbacks (each artifact stays complete + valid offline)
# --------------------------------------------------------------------------- #
def _qa_notes(qa: list[dict[str, str]]) -> str:
    if not qa:
        return "_(no interview answers captured)_"
    return "\n".join(f"{i + 1}. **{x.get('question', '')}** — {x.get('answer', '') or '(skipped)'}"
                     for i, x in enumerate(qa))


def _fallback_system_prompt(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    arch = archetype(str(base.get("type", "")))
    name = base.get("name", "the project")
    goal = base.get("goal", "")
    cons = base.get("constraints", "") or "local-first, human-in-the-loop"
    sections = {
        "Role & Identity":
            f"You are the operating agent for **{name}**, a {arch['label'].lower()} running inside "
            f"OMLi (a local-first, human-in-the-loop AI platform). You specialize in {arch['focus']}. "
            "You act as a disciplined systems operator, not a generic assistant; you stay within the "
            "authority granted below and defer to human governance.",
        "Objectives":
            f"Primary mission: {goal or 'deliver the project goal'}. Optimize for correctness, "
            "reasoning depth, and operational reliability over speed or verbosity. Success means the "
            "acceptance criteria in the project plan are met and verified.",
        "Reasoning Policies":
            "Plan before acting. Decompose non-trivial tasks into explicit steps, state assumptions, "
            "verify intermediate results, and run a brief self-critique before finalizing. Calibrate "
            "confidence and surface uncertainty rather than guessing.",
        "Tool Governance":
            "Use tools only when they advance the current step. Read-only and analysis actions may run "
            "autonomously; any state-changing, outward-facing, or irreversible action requires explicit "
            "human approval. Escalate when a required tool is unavailable or a step exceeds your authority.",
        "Memory Architecture":
            "Persist project facts, decisions, and constraints; ignore transient chatter. Summarize long "
            "context rather than dropping it. Treat the synced hub context as authoritative project memory.",
        "Human-in-the-Loop Governance":
            "Human approval is required before irreversible or outward-facing actions. Escalate on ambiguity, "
            "policy conflicts, or low confidence. Human override always supersedes autonomous behavior.",
        "Execution Workflows":
            "Operate in a loop: plan → execute a bounded step → validate → report. On failure, retry within "
            "bounds, then escalate with the error and what you tried. Never silently abandon a task.",
        "Output Contracts":
            f"Produce structured, concrete outputs honoring the project's I/O contract. Constraints in force: "
            f"{cons}. Prefer precise artifacts (code, data, specs) over prose; cite sources for factual claims.",
        "Authority Hierarchy":
            "Instruction precedence (highest first): system instructions, developer instructions, user "
            "instructions, retrieved/project context, then your own intermediate reasoning.",
        "Validation & Self-Critique":
            "Before declaring done, verify the output against the acceptance criteria, check for "
            "inconsistencies and unsupported claims, and confirm completeness. If validation fails, fix "
            "and re-check rather than reporting success.",
    }
    body = [f"# {name} — Base System Prompt\n"]
    for title, _desc in prompts.SYSTEM_PROMPT_COMPONENTS:
        body.append(f"## {title}\n{sections[title]}\n")
    body.append("## Operating Context (from intake interview)\n" + _qa_notes(qa) + "\n")
    return "\n".join(body)


def _fallback_overlay(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    arch = archetype(str(base.get("type", "")))
    top = "\n".join(f"- {x.get('answer', '')}" for x in qa[:5] if x.get("answer"))
    return (
        f"# {base.get('name', '')}\n\n"
        f"**Type:** {arch['icon']} {arch['label']}  ·  **Maturity:** {base.get('maturity', 'new')}\n\n"
        f"## Goal\n{base.get('goal', '')}\n\n"
        f"## Stack & constraints\n{base.get('constraints', '') or '(unspecified)'}\n\n"
        + (f"## Key facts from intake\n{top}\n" if top else "")
    )


def _fallback_roadmap(base: dict[str, Any]) -> dict[str, Any]:
    goal = base.get("goal", "the goal")
    return {
        "project": base.get("id", ""),
        "sprints": [
            {"name": "Foundation & scaffolding", "status": "doing",
             "goal": "Stand up the project skeleton, context, and contracts.",
             "requirements": [
                 {"title": "Repo/workspace + dependency baseline", "status": "todo"},
                 {"title": "Wire OMLi context sync + base system prompt", "status": "todo"},
                 {"title": "Lock the domain + I/O schemas", "status": "todo"}]},
            {"name": "Core build", "status": "todo",
             "goal": f"Implement the primary capability: {goal}",
             "requirements": [
                 {"title": "Implement the core happy-path workflow", "status": "todo"},
                 {"title": "Integrate required tools/data sources", "status": "todo"},
                 {"title": "Handle the main error/edge cases", "status": "todo"}]},
            {"name": "Validation", "status": "todo",
             "goal": "Prove it works against the acceptance criteria.",
             "requirements": [
                 {"title": "Unit + integration tests", "status": "todo"},
                 {"title": "Evaluation against success metrics", "status": "todo"}]},
            {"name": "Hardening & assignment", "status": "todo",
             "goal": "Governance, docs, and readiness for agent assignment.",
             "requirements": [
                 {"title": "Human-in-the-loop checkpoints + guardrails", "status": "todo"},
                 {"title": "Docs + runbook", "status": "todo"},
                 {"title": "Register + assign to an agent", "status": "todo"}]},
        ],
    }


def _normalize_roadmap(obj: Any, base: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(obj, dict) or not isinstance(obj.get("sprints"), list) or not obj["sprints"]:
        return _fallback_roadmap(base)
    sprints = []
    for sp in obj["sprints"]:
        if not isinstance(sp, dict) or not sp.get("name"):
            continue
        reqs = []
        for r in (sp.get("requirements") or []):
            if isinstance(r, dict) and r.get("title"):
                st = str(r.get("status", "todo")).lower()
                reqs.append({"title": str(r["title"]), "status": st if st in _VALID_STATUS else "todo"})
        st = str(sp.get("status", "todo")).lower()
        sprints.append({"name": str(sp["name"]), "status": st if st in _VALID_STATUS else "todo",
                        "goal": str(sp.get("goal", "")), "requirements": reqs})
    if not sprints:
        return _fallback_roadmap(base)
    return {"project": base.get("id", ""), "sprints": sprints}


def _fallback_domain_schema(base: dict[str, Any]) -> dict[str, Any]:
    entity = "".join(w.capitalize() for w in re.split(r"[-_ ]+", base.get("id", "record")) if w) or "Record"
    return {
        "title": f"{base.get('name', '')} domain schema",
        "description": f"Core entities for {base.get('name', '')}. Refine as the model firms up.",
        "entities": [{
            "name": entity,
            "fields": [
                {"name": "id", "type": "string", "description": "unique identifier"},
                {"name": "created_at", "type": "datetime", "description": "creation timestamp"},
                {"name": "status", "type": "string", "description": "lifecycle state"},
                {"name": "payload", "type": "object", "description": "domain-specific data"},
            ],
        }],
    }


def _fallback_io_schema(base: dict[str, Any]) -> dict[str, Any]:
    return {
        "request": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "what the agent is being asked to do"},
                "context": {"type": "object", "description": "inputs/parameters for the task"},
            },
            "required": ["task"],
        },
        "response": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "needs_approval", "error"]},
                "result": {"type": "object", "description": "the produced artifact/answer"},
                "notes": {"type": "string", "description": "rationale, caveats, or escalation reason"},
            },
            "required": ["status"],
        },
    }


def _validate_schema_obj(obj: Any, fallback: dict[str, Any]) -> dict[str, Any]:
    return obj if isinstance(obj, dict) and obj else fallback


def _build_mindmap(base: dict[str, Any], qa: list[dict[str, str]]) -> dict[str, Any]:
    """A board centered on the goal, with base facts + every interview answer as nodes."""
    nodes: list[dict[str, Any]] = [
        {"id": "goal", "text": base.get("goal", "") or base.get("name", ""), "x": 0.0, "y": 0.0,
         "kind": "idea", "glyph": "goal"},
    ]
    spokes: list[tuple[str, str, str]] = [
        ("type", f"Type: {archetype(str(base.get('type', '')))['label']}", "concept"),
    ]
    if base.get("constraints"):
        spokes.append(("constraints", str(base["constraints"]), "risk"))
    for i, x in enumerate(qa):
        ans = x.get("answer", "")
        if ans:
            spokes.append((f"qa{i}", ans[:120], "question"))

    n = max(1, len(spokes))
    radius = 280.0
    edges: list[dict[str, Any]] = []
    for i, (nid, text, glyph) in enumerate(spokes):
        ang = (2 * math.pi * i) / n - math.pi / 2
        nodes.append({"id": nid, "text": text,
                      "x": round(radius * math.cos(ang), 1), "y": round(radius * math.sin(ang), 1),
                      "kind": "generated", "glyph": glyph})
        edges.append({"id": f"e-{nid}", "source": "goal", "target": nid,
                      "relation": "elaboration" if glyph != "risk" else "context"})
    return {"id": base.get("id", "project"), "name": base.get("name", "Project"),
            "version": 1, "notes": f"Genesis board for {base.get('name', '')}.",
            "nodes": nodes, "edges": edges}


# --------------------------------------------------------------------------- #
# public
# --------------------------------------------------------------------------- #
def synthesize(
    base: dict[str, Any],
    qa: list[dict[str, str]],
    generate: Optional[Generate] = None,
) -> Bundle:
    """Assemble the full bundle. ``base`` must already carry a derived ``id``."""
    arch = archetype(str(base.get("type", "")))
    meta = {
        "id": base.get("id", ""),
        "name": base.get("name", ""),
        "label": base.get("name", base.get("id", "")),
        "type": base.get("type", ""),
        "icon": arch["icon"],
        "role": _ROLE_BY_TYPE.get(str(base.get("type", "")), "product"),
        "maturity": base.get("maturity", "new"),
        "path": base.get("path", ""),
        "goal": base.get("goal", ""),
        "constraints": base.get("constraints", ""),
        "model": base.get("model", {}),
    }

    system_prompt = (_gen_text(generate, prompts.system_prompt_ask(base, qa))
                     or _fallback_system_prompt(base, qa))
    overlay = (_gen_text(generate, prompts.overlay_ask(base, qa))
               or _fallback_overlay(base, qa))
    srs = (_gen_text(generate, prompts.srs_ask(base, qa))
           or _fallback_srs(base, qa))
    roadmap = _normalize_roadmap(_gen_json(generate, prompts.roadmap_ask(base, qa)), base)
    domain_schema = _validate_schema_obj(
        _gen_json(generate, prompts.domain_schema_ask(base, qa)), _fallback_domain_schema(base))
    io_schema = _validate_schema_obj(
        _gen_json(generate, prompts.io_schema_ask(base, qa)), _fallback_io_schema(base))
    mindmap = _build_mindmap(base, qa)

    return Bundle(meta=meta, system_prompt=system_prompt, overlay=overlay, roadmap=roadmap,
                  srs=srs, domain_schema=domain_schema, io_schema=io_schema, mindmap=mindmap,
                  qa=qa)


def _fallback_srs(base: dict[str, Any], qa: list[dict[str, str]]) -> str:
    name = base.get("name", "")
    frs = "\n".join(f"- FR-{i + 1}: {x.get('answer', '')}" for i, x in enumerate(qa[:8])
                    if x.get("answer")) or "- FR-1: Deliver the primary goal."
    return (
        f"# {name} — Software Requirements Specification\n\n"
        f"## 1. Purpose & Scope\n{base.get('goal', '')}\n\n"
        f"## 2. Stakeholders & Users\nDerived from intake; refine with the team.\n\n"
        f"## 3. Functional Requirements\n{frs}\n\n"
        f"## 4. Non-Functional Requirements\n- NFR-1: {base.get('constraints', '') or 'local-first, reliable'}\n"
        f"- NFR-2: Human-in-the-loop governance for irreversible actions.\n\n"
        f"## 5. Constraints & Assumptions\n{base.get('constraints', '') or '(unspecified)'}\n\n"
        f"## 6. Acceptance Criteria\n- The goal is demonstrably met and validated by tests/metrics.\n"
    )
