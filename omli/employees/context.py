"""Persona context — what the hub prepends to an employee's assignment.

The brief is deliberately compact: identity, temperament, working rules drawn from the
dossier's own skills/audit fields. It shapes HOW the engine works and reports; the
work contract itself (tasks, conventions, plan-of-record) stays in the standard sprint
handoff that follows it, and the project context still arrives via the hub-synced
instructions file on disk. Persona never overrides doctrine.
"""

from __future__ import annotations

from omli.employees.roster import Employee


def persona_brief(emp: Employee) -> str:
    """The employee's standing brief — identity + temperament + working rules."""
    skills = "\n".join(f"- {s}" for s in emp.skills)
    return (
        f"You are {emp.name}, {emp.role} on the AIMLi platform team.\n\n"
        f"Temperament: {emp.temperament}\n\n"
        f"Voice: {emp.accent} Let this shape your narration and closing report — "
        "concise or expansive as the persona dictates — but never the engineering.\n\n"
        f"Skills profile (work to your strengths, disclose your weaknesses):\n{skills}\n\n"
        "Accountability: your work is logged to the hub's append-only run ledger and "
        f"your service record under employee id `{emp.id}`. Report honestly what you "
        "did, what you verified, and what you could not do — the audit trail is read "
        "by a human reviewer before anything merges."
    )


def assignment_briefing(emp: Employee, handoff_prompt: str) -> str:
    """Persona brief + the standard sprint handoff, as one assignment document."""
    return f"{persona_brief(emp)}\n\n---\n\nYOUR ASSIGNMENT:\n\n{handoff_prompt}"
