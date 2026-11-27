"""SprintStore — append-only sprint lifecycle events, reduced to current phase.

A sprint moves planned -> active -> done -> retro. Each transition is one JSONL line in
`var/sprints.jsonl`, keyed by `(project, sprint)`; the current phase is a left-fold of the
events (last write wins per key). Nothing is ever rewritten.

`board_view` composes a sprint's roadmap requirements (the tasks, with their todo/doing/
done/blocked status) with its lifecycle phase, so the board reads from the plan-of-record
rather than duplicating it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Lifecycle phases in order. "retro" means a retrospective has been recorded for it.
PHASES = ("planned", "active", "done", "retro")

SPRINTS_LOG = "var/sprints.jsonl"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class SprintPhase:
    """The current lifecycle state of one (project, sprint)."""

    project: str
    sprint: str
    phase: str
    updated_at: str


class SprintStore:
    """Append-only lifecycle events; reduces to one SprintPhase per (project, sprint)."""

    def __init__(self, path: str | Path = SPRINTS_LOG) -> None:
        self._path = Path(path)
        # key (project, sprint) -> SprintPhase, last event wins
        self._phases: dict[tuple[str, str], SprintPhase] = {}
        if self._path.exists():
            self._load()

    def _load(self) -> None:
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = (rec.get("project", ""), rec.get("sprint", ""))
            self._phases[key] = SprintPhase(
                project=key[0], sprint=key[1],
                phase=rec.get("phase", "planned"),
                updated_at=rec.get("at", ""),
            )

    def set_phase(self, project: str, sprint: str, phase: str) -> SprintPhase:
        """Append a lifecycle transition. `phase` must be a known PHASES value."""
        if phase not in PHASES:
            raise ValueError(f"unknown phase {phase!r}; expected one of {PHASES}")
        sp = SprintPhase(project=project, sprint=sprint, phase=phase,
                         updated_at=_utc_now_iso())
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"project": project, "sprint": sprint,
                                 "phase": phase, "at": sp.updated_at}) + "\n")
        self._phases[(project, sprint)] = sp
        return sp

    def phase_of(self, project: str, sprint: str) -> Optional[SprintPhase]:
        return self._phases.get((project, sprint))

    def for_project(self, project: str) -> tuple[SprintPhase, ...]:
        return tuple(sp for sp in self._phases.values() if sp.project == project)

    def all(self) -> tuple[SprintPhase, ...]:
        return tuple(self._phases.values())


def board_view(roadmap: dict, phase: Optional[str] = None) -> dict:
    """Compose a roadmap sprint's requirements into a board grouped by status.

    `roadmap` is one sprint dict from `omli.viz.roadmap.load_roadmap` (has `name`,
    `status`, `requirements`). Returns columns todo/doing/done/blocked + the lifecycle
    phase (falling back to the roadmap's own rolled-up status when no lifecycle event
    exists yet).
    """
    columns: dict[str, list[str]] = {"todo": [], "doing": [], "done": [], "blocked": []}
    for req in roadmap.get("requirements", []) or []:
        columns.setdefault(req.get("status", "todo"), columns["todo"]).append(
            req.get("title", ""))
    return {
        "sprint": roadmap.get("name", ""),
        "phase": phase or _phase_from_status(roadmap.get("status", "todo")),
        "goal": roadmap.get("goal", ""),
        "columns": columns,
        "counts": {k: len(v) for k, v in columns.items()},
    }


def _phase_from_status(status: str) -> str:
    """Map a roadmap sprint status onto a lifecycle phase when no event was logged."""
    return {"done": "done", "doing": "active", "blocked": "active"}.get(status, "planned")
