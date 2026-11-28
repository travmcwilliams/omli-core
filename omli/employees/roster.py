"""Roster loader — packs/employees.yaml is the ONLY place an employee is named.

Fail-loud validation mirrors `omli.bridge.targets`: a dossier missing its identity,
engine binding, or auditability contract is a configuration error, not a warning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from omli.context.composer import hub_root
from omli.engines.spec import AUTONOMY_LEVELS, ENGINES

ROSTER_PACK = "packs/employees.yaml"

_REQUIRED = ("id", "name", "engine", "role", "temperament", "backstory",
             "resume", "physical_description", "accent", "skills", "auditability")


@dataclass(frozen=True)
class Employee:
    """One validated dossier from the personnel registry."""

    id: str
    name: str
    engine: str
    role: str
    temperament: str
    backstory: str
    resume: Mapping[str, Any]
    physical_description: str
    accent: str
    skills: tuple[str, ...]
    autonomy_ceiling: str
    requires_remediation_pass: bool
    commit_trailer: str
    audit_notes: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)


def _validate(entry: Mapping[str, Any], path: Path) -> Employee:
    missing = [k for k in _REQUIRED if not entry.get(k)]
    if missing:
        raise ValueError(
            f"{path}: employee {entry.get('id', '<no id>')!r} missing fields: {missing}")
    engine = str(entry["engine"])
    if engine not in ENGINES:
        raise ValueError(
            f"{path}: employee {entry['id']!r} bound to unknown engine {engine!r}; "
            f"known: {sorted(ENGINES)}")
    audit = entry["auditability"] or {}
    ceiling = str(audit.get("autonomy_ceiling", ""))
    if ceiling not in AUTONOMY_LEVELS:
        raise ValueError(
            f"{path}: employee {entry['id']!r} auditability.autonomy_ceiling "
            f"{ceiling!r} not one of {AUTONOMY_LEVELS}")
    if not audit.get("commit_trailer"):
        raise ValueError(
            f"{path}: employee {entry['id']!r} has no auditability.commit_trailer "
            "(work must be attributable)")
    return Employee(
        id=str(entry["id"]),
        name=str(entry["name"]),
        engine=engine,
        role=str(entry["role"]),
        temperament=str(entry["temperament"]).strip(),
        backstory=str(entry["backstory"]).strip(),
        resume=dict(entry["resume"]),
        physical_description=str(entry["physical_description"]).strip(),
        accent=str(entry["accent"]).strip(),
        skills=tuple(str(s) for s in entry["skills"]),
        autonomy_ceiling=ceiling,
        requires_remediation_pass=bool(audit.get("requires_remediation_pass", False)),
        commit_trailer=str(audit["commit_trailer"]),
        audit_notes=str(audit.get("notes", "")).strip(),
        raw=dict(entry),
    )


def load_roster(hub: Optional[Path] = None) -> dict[str, Employee]:
    """All employees keyed by id. Raises on a missing pack or an invalid dossier."""
    path = (hub or hub_root()) / ROSTER_PACK
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    entries = data.get("employees") or []
    if not entries:
        raise ValueError(f"{path}: no employees defined")
    roster: dict[str, Employee] = {}
    for entry in entries:
        emp = _validate(entry, path)
        if emp.id in roster:
            raise ValueError(f"{path}: duplicate employee id {emp.id!r}")
        roster[emp.id] = emp
    return roster
