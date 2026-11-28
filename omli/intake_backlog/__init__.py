"""Intake backlog — the dump app's missing promote step.

Backlog-destined dump items (pools flagged ``backlog: true`` in ``packs/intake_pools.yaml``)
flow into a per-project backlog (``context/projects/<name>.backlog.yaml``) where a
deterministic clarify checklist (``packs/backlog_intake.yaml``) decides whether each item is
``ready`` for planning or still ``clarifying``. Ready items feed the roadmap builder, which
writes a PROPOSAL (never the plan-of-record) — full-project or sub-scope-as-prefixed-sprints.

Distinct from ``omli.backlog`` (the project-chain processor): that package walks ingested
project fact sheets through the agent chain; this one curates idea backlogs.
"""

from omli.intake_backlog.clarify import Checklist, Question, is_ready, load_checklist, open_questions
from omli.intake_backlog.store import (
    backlog_path,
    backlog_projects,
    load_backlog,
    ready_items,
    stage_to_backlog,
)

__all__ = [
    "Checklist",
    "Question",
    "backlog_path",
    "backlog_projects",
    "is_ready",
    "load_backlog",
    "load_checklist",
    "open_questions",
    "ready_items",
    "stage_to_backlog",
]
