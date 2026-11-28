"""Compost — decompose a coarse roadmap into DoD-grade requirements, on demand.

The /compost surface: pick a project, let the hub build a deterministic
UNDERSTANDING of it (plan-of-record grade, sprint inventory, staleness, recent
commits, retrievable docs — no model call), let the human select PARTICULARS
(which sprints, how deep, which engine, extra guidance), then run ONE gated
authoring call through `omli.roadmap.author` (the Primitive 2 sandwich with the
evidence gate and the done-when DoD contract).

Output is a PROGRAM-named proposal (`<project>.program-<slug>.proposed.yaml`)
via `write_program_proposal` — never the plan-of-record, and never the
scanner-owned refresh slot, so a curated decomposition survives roadmap wakes.
Promotion stays a human act.

Named compost because that is what it does: raw plan material breaks down into
rich, usable structure.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Optional

from omli.roadmap.author import (
    MAX_REQS_PER_SPRINT, MAX_SPRINTS, assess_plan_of_record, author_proposal,
)
from omli.roadmap.collect import project_dir, registered_projects
from omli.roadmap.propose import write_program_proposal
from omli.roadmap.staleness import _git, assess as assess_staleness
from omli.viz.roadmap import load_roadmap

Generate = Callable[[str], str]

_SLUG_STRIP = re.compile(r"[^a-z0-9-]+")
_DEFAULT_SLUG = "compost"


def slugify(raw: Any) -> str:
    s = _SLUG_STRIP.sub("-", str(raw or "").strip().lower()).strip("-")
    return s[:40] or _DEFAULT_SLUG


def list_projects(hub: Optional[Path] = None) -> list[dict]:
    """Registry projects with just enough shape for the picker: plan grade + size."""
    out = []
    for entry in registered_projects(hub):          # entries are {id, path}
        name, pdir = entry["id"], entry["path"]
        verdict = assess_plan_of_record(name, pdir, hub)
        out.append({"project": name, "dir": pdir,
                    "plan_level": verdict["level"], "plan_reason": verdict["reason"],
                    "sprints": verdict["sprints"], "requirements": verdict["requirements"]})
    return out


def understand(project: str, proj_dir: Optional[str | Path] = None,
               hub: Optional[Path] = None) -> dict:
    """Deterministic project understanding — everything the human needs to pick
    particulars, none of it from a model (an LLM is never the first decision-maker)."""
    pdir = proj_dir if proj_dir is not None else project_dir(project, hub)
    verdict = assess_plan_of_record(project, pdir, hub)
    staleness = assess_staleness(project, pdir, hub)
    roadmap = load_roadmap(project, pdir, hub)

    sprints = []
    for sp in roadmap.get("sprints") or []:
        reqs = sp.get("requirements") or []
        sprints.append({
            "name": sp.get("name", ""),
            "status": sp.get("status", "todo"),
            "goal": sp.get("goal", ""),
            "requirements": len(reqs),
            "with_dod": sum(1 for r in reqs if r.get("dod")),
        })

    commits: list[str] = []
    if pdir and Path(pdir).is_dir():
        commits = [c.strip()[:100]
                   for c in (_git(["log", "-10", "--format=%s"], pdir) or "").splitlines()
                   if c.strip()]

    return {
        "project": project,
        "dir": str(pdir) if pdir else None,
        "plan": verdict,
        "staleness": {k: staleness.get(k) for k in
                      ("verdict", "days_since_revised", "commits_since_revised")},
        "roadmap_source": roadmap.get("source"),
        "sprints": sprints,
        "recent_commits": commits,
        "particulars": {  # defaults the form starts from
            "slug": _DEFAULT_SLUG,
            "engines": ["auto", "claude", "local", "offline"],
            "max_reqs_per_sprint": MAX_REQS_PER_SPRINT,
            "max_sprints": MAX_SPRINTS,
        },
    }


def _directives(focus_sprints: Optional[list[str]], max_reqs: Optional[int],
                guidance: str) -> list[str]:
    """Human particulars -> prompt constraints (rendered by the author's
    HUMAN-SELECTED PARTICULARS section)."""
    out = ["Decompose the plan: break sprints into concrete requirements, each ONE "
           "verifiable deliverable with a testable dod."]
    if focus_sprints:
        names = "; ".join(str(s).strip() for s in focus_sprints if str(s).strip())
        if names:
            out.append(f"Decompose ONLY these sprints, keeping their names verbatim: {names}. "
                       "Do not invent sprints outside this list.")
    if max_reqs:
        out.append(f"At most {int(max_reqs)} requirements per sprint.")
    if guidance.strip():
        out.append(guidance.strip()[:300])
    return out


def run(project: str, *, slug: str = _DEFAULT_SLUG, engine: str = "auto",
        focus_sprints: Optional[list[str]] = None, max_reqs: Optional[int] = None,
        guidance: str = "", proj_dir: Optional[str | Path] = None,
        hub: Optional[Path] = None, generate: Optional[Generate] = None,
        engine_label: Optional[str] = None) -> dict:
    """One gated decomposition run -> program-named proposal on disk + summary.

    `generate` is injectable for tests; otherwise the shared engine resolver
    picks it. Falls back exactly like the author path (the model is never the
    last decision-maker); the summary says which path produced the result.
    """
    slug = slugify(slug)
    pdir = proj_dir if proj_dir is not None else project_dir(project, hub)
    if generate is None and engine_label is None:
        from omli.roadmap.engine import resolve_generate
        generate, engine_label = resolve_generate(engine, f"decompose the {project} roadmap "
                                                          "into DoD-grade requirements")

    proposal = author_proposal(
        project, pdir, hub,
        generate=generate, engine_label=engine_label or "injected",
        directives=_directives(focus_sprints, max_reqs, guidance),
    )
    meta = proposal.setdefault("_meta", {})
    meta["kind"] = "program-proposal"
    meta["program_slug"] = slug
    meta["surface"] = "compost"

    path = write_program_proposal(project, slug, proposal, hub)

    reqs = [r for sp in proposal["sprints"] for r in (sp.get("requirements") or [])]
    return {
        "ok": True,
        "path": str(path),
        "project": project,
        "slug": slug,
        "engine": meta.get("engine", engine_label),
        "generated_from": meta.get("generated_from"),
        "fallback": meta.get("author_fallback"),
        "sprints": len(proposal["sprints"]),
        "requirements": len(reqs),
        "with_dod": sum(1 for r in reqs if r.get("dod")),
        "dods_dropped": meta.get("dods_dropped", 0),
        "proposal": {"sprints": proposal["sprints"]},
    }
