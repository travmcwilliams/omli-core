"""Entity-stamp a note — Metadata Is Law (Primitive 1).

Every persisted note carries the AIMLi 20-field entity stamp, built here from the
same `packs/entity_schema.yaml` the dump surface uses (no field names live in code).
The stamp is what the outbound send path reads to enforce a sensitivity floor
(see omli.notes.send), so a note can never leave the hub without one.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

from omli.dump.schema import EntitySchema, load_schema

_SCHEMA: Optional[EntitySchema] = None


def _schema() -> EntitySchema:
    global _SCHEMA
    if _SCHEMA is None:
        _SCHEMA = load_schema()
    return _SCHEMA


def stamp_for_note(*, note_id: str, title: str, distill: str = "", body: str = "",
                   owner: str = "unassigned", sensitivity: str = "",
                   project: str = "", overrides: Optional[Mapping[str, Any]] = None,
                   schema_path: str | Path | None = None) -> dict[str, Any]:
    """Build a coerced, complete entity stamp for a note.

    Deterministic fields are filled here (the pre-gate role); `sensitivity` is a
    conservative suggestion a human can escalate — never silently lowered. `overrides`
    lets a caller (or a human edit) set any field before coercion; the schema's
    `coerce` still enum-checks, clamps, and guarantees the required floor.
    """
    schema = load_schema(schema_path) if schema_path else _schema()
    raw: dict[str, Any] = {
        "Entity_Type": "Document",
        "Entity_Name": title or note_id,
        "Purpose": (distill or title or "atomic note")[:200],
        "Input": "user capture",
        "Process_Logic": "atomic note; distilled, typed-linked, RAG-indexed",
        "Output": "atomic note",
        "Owner": owner or "unassigned",
        "Linked_Entities": [],
        "Sensitivity": sensitivity or "Internal",
        "Visibility": "Internal",
        "Source_System": "OMLi notes",
        "Lineage_ID": note_id,
        "AIMLi_Loop_Stage": "Observe",
        "AI_Enhancement_Level": "Assisted",
        "Status": "Draft",
    }
    if project:
        raw["Linked_Entities"] = [f"project:{project}"]
    if overrides:
        raw.update(overrides)
    return schema.coerce(raw)


def sensitivity_of(stamp: Mapping[str, Any]) -> str:
    """The stamp's Sensitivity, or 'Internal' if somehow unset (never returns '')."""
    s = str((stamp or {}).get("Sensitivity", "")).strip()
    return s or "Internal"


def required_fields(schema_path: str | Path | None = None) -> tuple[str, ...]:
    return (load_schema(schema_path) if schema_path else _schema()).required
