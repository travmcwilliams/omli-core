"""Personnel layer — persona-bound engines with hub-orchestrated context and logging.

An *employee* is a persona bound to one coding-agent engine (`omli.engines`), defined
entirely as data in ``packs/employees.yaml`` (Primitive 1: this package contains zero
persona strings). The hub orchestrates:

* **context** — every assignment gets the employee's persona brief prepended to the
  standard sprint handoff, on top of the hub-synced project context the engine already
  reads on disk;
* **logging** — every run is stamped with the ``employee_id`` in the engine run log,
  and each employee has an append-only service record (``var/personnel/<id>.jsonl``)
  of hires, assignments, and outcomes (Primitive 4: events, never edits).

Auditability is a first-class dossier field: each employee declares an autonomy
ceiling, whether their work requires a remediation pass, and the commit trailer that
attributes their authorship.
"""

from __future__ import annotations

from omli.employees.context import assignment_briefing, persona_brief
from omli.employees.record import ServiceRecord
from omli.employees.roster import Employee, load_roster

__all__ = [
    "Employee",
    "ServiceRecord",
    "assignment_briefing",
    "load_roster",
    "persona_brief",
]
