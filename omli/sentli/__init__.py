"""omli.sentli — the agentic operations plane (NOC / SIEM / SOAR).

Plan of record: ``docs/design/sentli-agentic-ops-plane.md``. Sprints ``SENTLI S1``–``S10``
on ``context/projects/omli.roadmap.yaml``; live tree at ``/program/sentli``.

Nothing in the program is built yet. What IS available today is the measurement that
gates Phase 1: the research's one non-negotiable schema requirement is that every
operational event carry ``agent_identity`` and ``active_goal_id``, and S2 makes 100%
coverage a hard gate. ``coverage`` measures where that stands right now, so the gate is
scored against a real baseline rather than an assumption.

Deterministic by construction — it reads logs and counts fields. No model call anywhere,
so Primitive 2 holds trivially; it only reads, so Primitives 4 and 5 are untouched.

    python -m omli.sentli              # coverage audit + SENTLI program status
    python -m omli.sentli --full       # scan every logdb record (slow: ~2M rows)
"""

from __future__ import annotations

from omli.sentli.coverage import (
    REQUIRED_FIELDS,
    CoverageReport,
    FieldCoverage,
    audit,
)

__all__ = ["REQUIRED_FIELDS", "CoverageReport", "FieldCoverage", "audit"]
