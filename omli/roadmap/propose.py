"""Derive a refreshed roadmap from a project's repo state — and write it as a PROPOSAL.

The hub already knows how to read a roadmap out of a project's own plan files
(`viz.roadmap._scan_markdown`: headings -> sprints, checkboxes -> requirements) — it just
never persisted the result. This module reuses that scanner to build a candidate roadmap
from what the repo currently says, stamps provenance, and writes it to a *proposals*
directory so a human can review and promote it.

Propose-only (Primitive: propose-only by default). `write_proposal` NEVER touches the
authoritative `context/projects/<name>.roadmap.yaml`; it only writes
`context/projects/proposals/<name>.roadmap.proposed.yaml`. Promotion into the
plan-of-record stays a human act.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

from omli.context.composer import hub_root
from omli.viz.roadmap import _scan_markdown, _stats, load_roadmap


def proposal_dir(hub: Optional[Path] = None) -> Path:
    return (hub or hub_root()) / "context" / "projects" / "proposals"


def proposal_path(project: str, hub: Optional[Path] = None) -> Path:
    return proposal_dir(hub) / f"{project}.roadmap.proposed.yaml"


def program_proposal_path(project: str, slug: str, hub: Optional[Path] = None) -> Path:
    """A PROGRAM-named proposal file. Distinct from `proposal_path` on purpose:
    the roadmap wake regenerates `<project>.roadmap.proposed.yaml` and would
    clobber a hand-curated program left there (learned 2026-07-07)."""
    return proposal_dir(hub) / f"{project}.program-{slug}.proposed.yaml"


def _skeleton(project: str) -> dict:
    """A minimal starter plan for a project whose repo exposes no scannable plan."""
    return {
        "project": project,
        "sprints": [{
            "name": "Scope this project",
            "status": "todo",
            "goal": "No plan files were found to scan; author the real scope of record.",
            "requirements": [
                {"title": "Define the first sprint's goal", "status": "todo"},
                {"title": "List the requirements that satisfy it", "status": "todo"},
            ],
        }],
    }


def build_proposal(project: str, proj_dir: Optional[str | Path],
                   hub: Optional[Path] = None, *,
                   now: Optional[datetime] = None) -> dict:
    """Build a candidate roadmap dict for `project` from its repo's own plan files.

    Scans the project directory's markdown plan files; falls back to a scoping skeleton
    when nothing is scannable. Carries a `_meta` block (provenance): source, when it was
    generated, and whether an authoritative roadmap already exists (so a reviewer can diff).
    The returned dict is ready for `write_proposal` (or inspection in tests).
    """
    now = now or datetime.now(timezone.utc)
    scanned = {"source": "none", "sprints": []}
    if proj_dir and Path(proj_dir).is_dir():
        scanned = _scan_markdown(Path(proj_dir))

    sprints = scanned.get("sprints") or []
    if sprints:
        proposal = {"project": project, "sprints": sprints}
        source = scanned.get("source", "scanned")
    else:
        proposal = _skeleton(project)
        source = "skeleton"

    existing = load_roadmap(project, proj_dir, hub)
    proposal["_meta"] = {
        "kind": "roadmap-proposal",
        "generated_at": now.isoformat(),
        "generated_from": source,
        "replaces_existing": existing.get("source") == "yaml",
        "proposed_stats": _stats(proposal["sprints"]),
    }
    return proposal


def write_proposal(project: str, proposal: dict, hub: Optional[Path] = None) -> Path:
    """Write a proposal YAML under context/projects/proposals/ (never the plan-of-record).

    Returns the path written. The file leads with a comment making its non-authoritative
    status explicit and pointing at the file a human would promote it into.
    """
    path = proposal_path(project, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    target = f"context/projects/{project}.roadmap.yaml"
    meta = proposal.get("_meta", {})
    header = (
        f"# PROPOSED roadmap refresh for {project} — NOT the plan-of-record.\n"
        f"# Generated from repo state ({meta.get('generated_from', 'scan')}) "
        f"at {meta.get('generated_at', 'unknown')}.\n"
        f"# Review, then promote by copying the sprints into {target}.\n"
    )
    path.write_text(header + yaml.safe_dump(proposal, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return path


def write_program_proposal(project: str, slug: str, proposal: dict,
                           hub: Optional[Path] = None) -> Path:
    """Write a program proposal YAML (never the plan-of-record, never the
    scanner-owned refresh slot). Promotion = a human APPENDS the sprints to
    the plan-of-record; the header says so."""
    path = program_proposal_path(project, slug, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    target = f"context/projects/{project}.roadmap.yaml"
    meta = proposal.get("_meta", {})
    header = (
        f"# PROGRAM proposal '{slug}' for {project} — NOT the plan-of-record.\n"
        f"# Generated ({meta.get('generated_from', 'unknown')}) "
        f"at {meta.get('generated_at', 'unknown')}.\n"
        f"# Review, then promote by APPENDING the sprints to {target}.\n"
        "# This file is not touched by the roadmap wake; it is safe to curate.\n"
    )
    path.write_text(header + yaml.safe_dump(proposal, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return path


def proposal_is_current(project: str, proj_dir: Optional[str | Path],
                        hub: Optional[Path] = None) -> bool:
    """True if a proposal already exists and post-dates the project's latest commit.

    Lets the wake stay idempotent: once a proposal reflects current HEAD there is no new
    work to re-propose, so a repeat wake writes nothing. Falls back to "not current" (i.e.
    re-propose) whenever git state can't be read.
    """
    path = proposal_path(project, hub)
    if not path.exists():
        return False
    if not (proj_dir and Path(proj_dir).is_dir()):
        return True  # can't check git; a proposal exists — leave it be
    from omli.roadmap.staleness import _git

    last = _git(["log", "-1", "--format=%ct"], proj_dir)
    if last is None:
        return True
    try:
        last_commit = float(last)
    except ValueError:
        return True
    return path.stat().st_mtime >= last_commit
