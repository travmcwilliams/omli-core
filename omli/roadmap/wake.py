"""Wake OMLi to refresh roadmaps that have gone stale — no daemon, on demand.

Mirrors `omli.retro.wake`: `run_due` scans *every* registered project (the registry view
from `retro.collect.list_projects`), assesses each roadmap's staleness, and for the stale
or missing ones writes a refreshed roadmap PROPOSAL derived from repo state. A SessionStart
sync calls this to "wake OMLi up"; it can also be run from the CLI.

Idempotent: a project whose proposal already post-dates its latest commit is skipped, so a
repeat wake with no new work writes nothing. Propose-only — the authoritative plan-of-record
is never mutated here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from omli.beacon import beat
from omli.roadmap.collect import registered_projects
from omli.roadmap.propose import build_proposal, proposal_is_current, write_proposal
from omli.roadmap.staleness import assess

# Verdicts that warrant a proposed refresh.
_DUE = {"missing", "stale"}


def stale_roadmaps(hub: Optional[Path] = None, *,
                   projects: Optional[list[dict]] = None) -> list[dict]:
    """Every registered project whose roadmap is missing or stale (with its assessment)."""
    due: list[dict] = []
    for proj in (projects if projects is not None else registered_projects(hub)):
        pid, ppath = proj["id"], proj.get("path")
        a = assess(pid, ppath, hub)
        if a["verdict"] in _DUE:
            due.append(a)
    return due


def run_due(hub: Optional[Path] = None, *,
            projects: Optional[list[dict]] = None,
            force: bool = False) -> list[dict]:
    """Propose a refresh for every stale / missing roadmap. Returns what was proposed.

    Each result: {project, verdict, proposal_path, stats}. Skips a project whose proposal is
    already current (unless `force`). Fires a `roadmap-proposal` beacon per write so the
    Mind records the activity. Never raises for a single project — one bad repo can't abort
    the sweep.
    """
    proposed: list[dict] = []
    for a in stale_roadmaps(hub, projects=projects):
        pid, ppath = a["project"], a["path"]
        try:
            if not force and proposal_is_current(pid, ppath, hub):
                continue
            proposal = build_proposal(pid, ppath, hub)
            path = write_proposal(pid, proposal, hub)
        except Exception:  # noqa: BLE001 - one project must not break the sweep
            continue
        stats = proposal["_meta"]["proposed_stats"]
        beat(pid, "roadmap-proposal", "done",
             detail=f"{a['verdict']} → proposed {stats['sprints']} sprint(s), "
                    f"{stats['total']} req(s)",
             verdict=a["verdict"], commits_since_revised=a["commits_since_revised"])
        proposed.append({"project": pid, "verdict": a["verdict"],
                         "proposal_path": str(path), "stats": stats})
    return proposed
