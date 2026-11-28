"""Stage 1 (5 base questions + archetypes) and the adaptive Stage-2 interview.

The 5 base questions are the minimum that lets OMLi (a) route to a model, (b)
derive a good next-10, and (c) seed the registry/overlay/roadmap. The 10 follow-up
questions are produced ONE AT A TIME, each adapted to the goal + answers so far —
exactly the discovery protocol the system-prompt architect spec mandates. If no
model is reachable, a deterministic template list keeps the interview moving.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any, Callable, Optional

from omli.models.errors import ModelError

Generate = Callable[[str], str]

INTERVIEW_TOTAL = 10

# --------------------------------------------------------------------------- #
# Stage 1 — the curated archetypes and the 5 base questions
# --------------------------------------------------------------------------- #
ARCHETYPES: list[dict[str, str]] = [
    {"id": "research", "label": "Research / analysis", "icon": "🔬",
     "focus": "research questions, data sources, methodology, what a finding looks like"},
    {"id": "product", "label": "Product / app", "icon": "🚀",
     "focus": "users, core flows, UX surface, success metrics, scope boundaries"},
    {"id": "library", "label": "Library / tool", "icon": "🧰",
     "focus": "public API, consumers, compatibility, packaging, testing surface"},
    {"id": "data-ml", "label": "Data / ML pipeline", "icon": "📊",
     "focus": "inputs, features, targets, leakage, evaluation, serving"},
    {"id": "agent", "label": "Autonomous agent / automation", "icon": "🤖",
     "focus": "autonomy level, tools, governance/approval, memory, failure handling"},
    {"id": "infra", "label": "Infrastructure / platform", "icon": "🏗️",
     "focus": "services, interfaces, reliability targets, security, operations"},
]
_ARCHETYPE_IDS = {a["id"] for a in ARCHETYPES}


def archetype(type_id: str) -> dict[str, str]:
    for a in ARCHETYPES:
        if a["id"] == type_id:
            return a
    return {"id": type_id or "product", "label": type_id or "product", "icon": "📦",
            "focus": "users, scope, success criteria, constraints"}


# The 5 base questions, as a spec the page renders. `kind` drives the input widget.
BASE_QUESTIONS: list[dict[str, Any]] = [
    {"id": "name", "kind": "text", "required": True,
     "label": "Project name",
     "placeholder": "e.g. Acme Insight Engine",
     "help": "A human name — OMLi derives the kebab-case id and paths from it."},
    {"id": "type", "kind": "select", "required": True,
     "label": "Project type",
     "options": [{"value": a["id"], "label": f'{a["icon"]} {a["label"]}'} for a in ARCHETYPES],
     "help": "Sets the interview focus and biases which model OMLi chooses."},
    {"id": "goal", "kind": "textarea", "required": True,
     "label": "Primary goal — what does “done” look like?",
     "placeholder": "In one or two sentences: the outcome that means this project succeeded.",
     "help": "The single most important field — it drives the 10 follow-up questions."},
    {"id": "maturity", "kind": "maturity", "required": True,
     "label": "New or existing? Where does it live?",
     "options": [{"value": "new", "label": "Greenfield (new)"},
                 {"value": "existing", "label": "Existing codebase"}],
     "path_placeholder": "Path on disk, e.g. D:/projects/my-project (optional for now)",
     "help": "Greenfield → scaffold questions; existing → extend/audit questions."},
    {"id": "constraints", "kind": "textarea", "required": False,
     "label": "Constraints & stack",
     "placeholder": "language/runtime + hard constraints: local-first, offline, private, "
                    "paper-only, budget, deadline…",
     "help": "Grounds the agent profile and keeps the follow-up questions realistic."},
]


def derive_id(name: str) -> str:
    """Kebab-case, filesystem- and registry-safe id derived from a display name."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "").strip().lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug or "project")[:64]


# --------------------------------------------------------------------------- #
# Stage 2 — the adaptive interview
# --------------------------------------------------------------------------- #
# Deterministic fallback: the discovery objectives, in order. Each maps onto a
# component the base system prompt must define, so even offline the 10 answers
# fully populate the synthesized profile.
_FALLBACK_QUESTIONS: list[str] = [
    "Who are the intended users or operators, and what is their level of expertise?",
    "How much autonomy should the system have — advisory only, semi-autonomous with "
    "checkpoints, or fully autonomous within bounds?",
    "Which tools, integrations, or data sources must it use (APIs, files, browser, shell, "
    "databases, models)?",
    "What depth of reasoning is required — single-shot answers, or multi-step planning and "
    "decomposition?",
    "What are the human-in-the-loop checkpoints — which actions require explicit approval "
    "before they run?",
    "What must persist across sessions (memory/context), and what should deliberately be "
    "ignored or forgotten?",
    "What are the primary end-to-end workflows the system runs, step by step?",
    "What does a correct, high-quality output look like — format, structure, and artifacts?",
    "What are the hard boundaries — actions it must never take, irreversible operations, and "
    "rate/scope limits?",
    "How is success validated — tests, metrics, or acceptance criteria that prove it works?",
]


def _interview_prompt(base: dict[str, Any], answers: list[dict[str, str]]) -> str:
    arch = archetype(str(base.get("type", "")))
    asked = "\n".join(
        f"  Q{i + 1}: {qa.get('question', '')}\n     A: {qa.get('answer', '')}"
        for i, qa in enumerate(answers)
    ) or "  (none yet)"
    nxt = len(answers) + 1
    return (
        "You are a senior AI-systems architect conducting requirements elicitation for a new "
        "project that will run inside OMLi, a local-first, human-in-the-loop AI platform. "
        "You are building toward a production-grade base system prompt and project plan.\n\n"
        f"PROJECT NAME: {base.get('name', '')}\n"
        f"TYPE: {arch['label']} (focus on: {arch['focus']})\n"
        f"PRIMARY GOAL: {base.get('goal', '')}\n"
        f"MATURITY: {base.get('maturity', 'new')}   "
        f"CONSTRAINTS/STACK: {base.get('constraints', '') or '(unspecified)'}\n\n"
        f"INTERVIEW SO FAR (target {INTERVIEW_TOTAL} questions total):\n{asked}\n\n"
        f"Ask the SINGLE next most necessary question (#{nxt}) to gather the information still "
        "missing to build, research, and assign this project. Adapt to what's already known — "
        "do not repeat a topic already answered. Prefer the most decision-critical gap.\n"
        "Reply with ONLY a JSON object: {\"question\": \"...\", \"why\": \"one short clause on "
        "why it matters\"}. No prose, no markdown."
    )


def _parse_question(text: str) -> Optional[dict[str, str]]:
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return None
    q = str(obj.get("question", "")).strip()
    if not q:
        return None
    return {"question": q, "why": str(obj.get("why", "")).strip()}


_STOP = set(
    "the a an and or of to for in on with by is are be as at it this that these those "
    "will would should could can may might must from into over under your you we our us "
    "i me my they them their it's its if then than so but not no yes do does done has have "
    "had been being was were am also more most some any all each every other such only just "
    "via per about across within without between e.g eg etc using use used build built make "
    "made want need needs needed project goal what when where which who whom how why".split()
)


def context_words(base: dict[str, Any], answers: list[dict[str, str]], n: int = 16) -> list[dict[str, Any]]:
    """The salient terms the model is weighing for the next question — for the word cloud.

    Drawn from exactly what feeds the interview prompt: the goal, the archetype focus,
    the stack/constraints, the name, and every answer so far. Weighted 1..5 by frequency.
    """
    parts = [str(base.get("goal", "")), str(base.get("constraints", "")),
             archetype(str(base.get("type", ""))).get("focus", ""), str(base.get("name", ""))]
    parts += [str(x.get("answer", "")) for x in answers]
    toks = re.findall(r"[a-zA-Z][a-zA-Z0-9+\-]{2,}", " ".join(parts).lower())
    counts = Counter(t for t in toks if t not in _STOP)
    top = counts.most_common(n)
    if not top:
        return []
    hi = top[0][1]
    return [{"text": w, "weight": 1 + (round(4 * (c - 1) / (hi - 1)) if hi > 1 else 0)}
            for w, c in top]


def next_question(
    base: dict[str, Any],
    answers: list[dict[str, str]],
    generate: Optional[Generate] = None,
) -> dict[str, Any]:
    """The next adaptive interview question, or ``done`` once 10 are answered.

    Tries the model for an adapted question; on any failure (no model, bad output)
    falls back to the next templated discovery question so the wizard never stalls.
    """
    index = len(answers)
    if index >= INTERVIEW_TOTAL:
        return {"done": True, "index": index, "total": INTERVIEW_TOTAL}

    parsed: Optional[dict[str, str]] = None
    source = "template"
    if generate is not None:
        try:
            parsed = _parse_question(generate(_interview_prompt(base, answers)))
        except ModelError:
            parsed = None
        except Exception:
            parsed = None
        if parsed is not None:
            source = "model"

    if parsed is None:
        parsed = {"question": _FALLBACK_QUESTIONS[index], "why": ""}

    return {
        "done": False,
        "index": index,
        "number": index + 1,
        "total": INTERVIEW_TOTAL,
        "question": parsed["question"],
        "why": parsed.get("why", ""),
        "source": source,
        "context_words": context_words(base, answers),
    }
