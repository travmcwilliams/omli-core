"""Model asks for the prose documents in a dossier.

When a model is reachable, the generator prefers its output over the deterministic
builder for the *prose* documents (SRS, plans, market analysis, blog post, branding).
Each ask embeds a compact, factual brief so the model writes about the real project rather
than inventing one, and pins the output format to markdown. The deck and the OMLi context
requirements are always built deterministically (they must be structurally exact), so they
have no ask here.

Every ask is a pure function of :class:`~omli.dossier.sources.ProjectFacts`.
"""

from __future__ import annotations

from omli.dossier.sources import ProjectFacts

_MAX_ASSESS = 900


def facts_brief(f: ProjectFacts) -> str:
    """A compact factual brief shared by every ask — the model's ground truth."""
    reqs = []
    for sp in (f.roadmap.get("sprints") or []):
        for r in (sp.get("requirements") or []):
            t = str(r.get("title") or "").strip()
            if t:
                reqs.append(t)
    sp = f.current_sprint or {}
    lines = [
        f"PROJECT: {f.name} (id: {f.id})",
        f"SUMMARY: {f.summary or '(none ingested)'}",
        f"LANGUAGES: {', '.join(f.languages) or 'unknown'}",
        f"KEY DEPENDENCIES: {', '.join(f.top_dependencies) or 'none detected'}",
        f"CODE CENSUS: {', '.join(f'{k} {v}' for k, v in f.code_census.items()) or 'unknown'}",
        f"ROADMAP COMPLETION: {f.completion}%",
        f"CURRENT SPRINT: {sp.get('name', 'unscheduled')} ({sp.get('status', 'todo')})"
        + (f" — {sp['goal']}" if sp.get('goal') else ""),
    ]
    if reqs:
        lines.append("REQUIREMENTS: " + "; ".join(reqs[:12]))
    if f.assessment:
        lines.append("LATEST ASSESSMENT: " + f.assessment[:_MAX_ASSESS])
    return "\n".join(lines)


def _ask(f: ProjectFacts, instruction: str) -> str:
    return (
        "You are a precise technical writer producing one document for a real software "
        "project. Use ONLY the facts in the brief; do not invent capabilities, metrics, or "
        "customers. Where a fact is unknown, write cautiously rather than fabricating. "
        "Output GitHub-flavored Markdown only — no preamble, no code fence around the whole "
        "document, start at the top-level heading.\n\n"
        f"=== PROJECT BRIEF ===\n{facts_brief(f)}\n=== END BRIEF ===\n\n"
        f"TASK: {instruction}"
    )


def srs_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a Software Requirements Specification for {f.name}. Include: "
                   "Purpose & Scope, Stakeholders, Functional Requirements (as FR-N, derived "
                   "from the requirements in the brief), Non-Functional Requirements "
                   "(governance, provenance, local-first, reliability), External Interfaces, "
                   "Constraints & Assumptions, Acceptance Criteria, and Traceability.")


def project_plan_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a Project Plan for {f.name}. Include: Objectives, Scope, a "
                   "Milestones table derived from the roadmap sprints, Workstreams, a phased "
                   "(not date-bound) Timeline, lightweight RACI roles, Risks & Mitigations, "
                   "and a Definition of Done.")


def test_plan_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a Test Plan for {f.name}. Include: Scope & Objectives, Test Levels "
                   "(unit/integration/e2e/governance), a requirement-traced Test Items table "
                   "(TC-N ↔ FR-N), Tooling & Environment, Entry/Exit Criteria, Coverage "
                   "Targets, and Defect Management. Assume local-first, offline-reproducible "
                   "tests.")


def sustainment_plan_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a Sustainment & Operations Plan for {f.name}. Include: Ownership & "
                   "Support, Monitoring & Observability, Maintenance Cadence, Dependency & "
                   "Security Management, Backup & Recovery, Capacity & Performance, "
                   "Deprecation/EOL, and Service Objectives. Reflect a local-first, "
                   "human-in-the-loop system.")


def cicd_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a CI/CD Pipeline document for {f.name}. Include: Branch Strategy, "
                   "Pipeline Stages, a concrete reference GitHub Actions workflow in a ```yaml "
                   "block appropriate to the stack, Quality Gates, Secrets & Environments, and "
                   "Rollback. Keep the workflow runnable and minimal.")


def market_analysis_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write a Business & Market Analysis for {f.name}. Include: Problem & "
                   "Opportunity, Target Segments, Value Proposition, Competitive Landscape, "
                   "Differentiation, Business Model Options, Go-to-Market, and Risks & Caveats. "
                   "Be honest that any market sizing is directional, not a validated TAM.")


def blog_post_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write an engaging announcement blog post introducing {f.name} to a "
                   "technical audience. Narrative prose (not a spec): a hook on the problem, "
                   "what it is, how it works under the hood, where it stands on its roadmap, "
                   "and what's next. Confident and concrete, never hypey. ~600-800 words.")


def branding_ask(f: ProjectFacts) -> str:
    return _ask(f, f"Write Branding Suggestions for {f.name}. Include: Positioning Statement, "
                   "Name Rationale, 3 Tagline Options, Voice & Tone, a Color Palette with "
                   "concrete hex values, Typography, Logo Concept Directions, and Feature "
                   "Naming guidance. Keep it consistent with a technical, local-first, "
                   "governed product.")
