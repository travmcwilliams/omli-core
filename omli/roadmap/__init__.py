"""Roadmap maintenance — keep every registered project's plan-of-record honest.

The rest of the hub is mature at *reading* roadmaps (loader, stats, timeline, retros,
suggestions). This package is the missing *maintain* half:

  * staleness — is a project's roadmap drifting from what its repo actually did?
  * propose   — derive a refreshed roadmap from repo state (the project's own plan
                files + git activity) and write it as a PROPOSAL for human review.
  * wake      — sweep every registered project and propose refreshes for the stale /
                missing ones. Runs on session start (like retro), never as a daemon.

Propose-only (Primitive: propose-only by default): a wake never overwrites the
authoritative `context/projects/<name>.roadmap.yaml`; it writes
`context/projects/proposals/<name>.roadmap.proposed.yaml` for a human to accept.
No project names are hardcoded here — the registry is the only name→path map.
"""

from omli.roadmap.staleness import assess, STALE_COMMITS, STALE_DAYS
from omli.roadmap.propose import build_proposal, write_proposal, proposal_path
from omli.roadmap.wake import run_due, stale_roadmaps

__all__ = [
    "assess",
    "STALE_COMMITS",
    "STALE_DAYS",
    "build_proposal",
    "write_proposal",
    "proposal_path",
    "run_due",
    "stale_roadmaps",
]
