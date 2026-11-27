"""Link an Up-Next pool card to the roadmap plan-of-record.

The bug this fixes: a "plan the next milestone / begin sprint" suggestion added to the
Mind's Up-Next pool only lived in ``var/up_next.json`` — working it never touched the
roadmap, so the sprint the user expected to see was never created. Here the card's action
is materialised **when it is worked** (the chosen semantics): a ``sprint``-tagged card,
on run, ensures its target sprint exists on the hub roadmap and hands off a prompt to work
it.

Primitive-safe: the only write is :func:`omli.viz.roadmap.add_sprint`, which *appends* a
new sprint (a new record — never a mutation of an existing one), so P4 (immutable +
append-only) holds. If the card already names an existing sprint, nothing is written and
that sprint is simply worked. Pure enough to unit-test: pass ``hub`` / ``proj_dir`` and it
reads and writes only those roadmap files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional


def is_sprint_card(card: dict[str, Any]) -> bool:
    """A pool card whose action is 'plan / begin a sprint' (tag set by suggest.py)."""
    return str((card or {}).get("tag", "")).strip().lower() == "sprint"


def materialize_sprint_for_card(
    card: dict[str, Any], *, project: str,
    proj_dir: Optional[str | Path] = None, hub: Optional[Path] = None,
) -> dict[str, Any]:
    """Ensure the sprint a sprint-card refers to exists on the roadmap; return its state.

    - If the card's ``ref`` names a sprint already on the roadmap → use it (no write).
    - Otherwise → append a new todo sprint (``ref`` name, else "Next sprint") via the
      sanctioned append-only writer, seeded empty (Claude plans its requirements when it
      works it).

    Returns ``{"sprint": name, "created": bool, "open_tasks": [title, ...], "goal": str}``.
    """
    from omli.viz.roadmap import add_sprint, load_roadmap

    ref = str((card or {}).get("ref") or "").strip()
    goal = str((card or {}).get("why") or "").strip()
    rm = load_roadmap(project, proj_dir, hub)
    sprints = rm.get("sprints", []) or []
    existing = next((s for s in sprints if ref and s.get("name") == ref), None)

    if existing is not None:
        name, created = str(existing.get("name")), False
    else:
        written = add_sprint(project, ref or "Next sprint", [], goal=goal, hub=hub)
        name, created = str(written.get("name")), True

    # Re-read so open tasks reflect the (possibly just-written) sprint.
    rm2 = load_roadmap(project, proj_dir, hub)
    sp = next((s for s in rm2.get("sprints", []) or [] if s.get("name") == name), None)
    open_tasks = [str(r.get("title")) for r in ((sp or {}).get("requirements") or [])
                  if r.get("status") != "done"]
    return {"sprint": name, "created": created, "open_tasks": open_tasks, "goal": goal}


def sprint_handoff_prompt(project: str, sprint: str, open_tasks: list[str],
                          *, goal: str = "", agent_doc: str = "CLAUDE.md") -> str:
    """The ready-to-run agent prompt for working (or first planning) a roadmap sprint.

    ``agent_doc`` names the project-instructions file the engine reads (CLAUDE.md for
    Claude, AGENTS.md for Codex/Grok — see ``omli.engines.spec``); the default keeps the
    original Claude handoff wording verbatim.
    """
    if open_tasks:
        tasks = "\n".join(f"  {i + 1}. {t}" for i, t in enumerate(open_tasks))
        return (f'Work the "{sprint}" sprint for the "{project}" project.\n\n'
                f'Goal: {goal or sprint}\n\nTasks:\n{tasks}\n\n'
                f"Read {agent_doc} first, then implement each task following the project's "
                "conventions, committing as you go; each maps to a requirement in the OMLi "
                "plan-of-record.")
    return (f'Plan and start the "{sprint}" sprint for the "{project}" project.\n\n'
            "This sprint was just added to the roadmap plan-of-record and has no "
            "requirements yet.\n\n"
            "HOW TO PROCEED:\n"
            f"1. Read {agent_doc} and the roadmap "
            f"(context/projects/{project}.roadmap.yaml) to orient.\n"
            "2. Propose 3-6 concrete, actionable requirements for this sprint and append "
            "them under it in the roadmap YAML.\n"
            "3. Implement each end to end, matching the surrounding code's conventions and "
            "committing as you go.")
