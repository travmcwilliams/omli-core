"""Load the entity schema (packs/entity_schema.yaml) and validate/coerce a stamp.

The schema is DATA (Primitive 1); this loader knows only the generic shape. It exposes the
enums, the required set, and the gate split (which fields a model may propose vs. which the
pre-gate fills deterministically), and a `coerce` that is the deterministic POST-gate: it
drops out-of-enum values, clamps lengths, restricts Tags_Terms to a passed allow-set, and
guarantees every required field is present.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_PACK = _ROOT / "packs" / "entity_schema.yaml"


@dataclass(frozen=True)
class EntitySchema:
    schema_version: str
    fields: tuple[str, ...]
    required: tuple[str, ...]
    entity_types: tuple[str, ...]
    enums: Mapping[str, tuple[str, ...]]
    model_proposes: tuple[str, ...]
    deterministic: tuple[str, ...]
    clamp: Mapping[str, int]
    max_tags: int
    defaults: Mapping[str, str]

    def _valid_enum(self, field: str, value: str) -> bool:
        if field == "Entity_Type":
            return value in self.entity_types
        allowed = self.enums.get(field)
        return value in allowed if allowed else True

    def coerce(self, stamp: Mapping[str, Any], *, allowed_tags: Iterable[str] = ()) -> dict[str, Any]:
        """Deterministic post-gate: enum-check, clamp, tag allow-list, fill required from defaults."""
        allow = set(allowed_tags)
        out: dict[str, Any] = {}
        for field in self.fields:
            value = stamp.get(field)
            if field == "Tags_Terms":
                tags = value if isinstance(value, list) else []
                seen: list[str] = []
                for t in tags:                       # only already-approved registry ids survive
                    t = str(t).strip()
                    if t in allow and t not in seen:
                        seen.append(t)
                out[field] = seen[: self.max_tags]
                continue
            if field == "Linked_Entities":
                out[field] = [str(x) for x in value] if isinstance(value, list) else []
                continue
            s = "" if value is None else str(value).strip()
            if s and field in self.clamp:
                s = s[: self.clamp[field]]
            if s and (field == "Entity_Type" or field in self.enums) and not self._valid_enum(field, s):
                s = ""                                # invalid enum -> treat as unset, default fills it
            out[field] = s
        # guarantee the required floor from defaults (never persist an incomplete stamp)
        for field in self.required:
            if not out.get(field):
                out[field] = str(self.defaults.get(field, "TBD"))
        return out


def _tuple(value: Any) -> tuple[str, ...]:
    return tuple(str(x) for x in value) if isinstance(value, list) else ()


def load_schema(path: str | Path | None = None) -> EntitySchema:
    p = Path(path) if path else _DEFAULT_PACK
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "fields" not in data or "required" not in data:
        raise ValueError(f"entity schema pack {p}: needs 'fields' and 'required'")
    classify = data.get("classify") or {}
    enums_raw = data.get("enums") or {}
    return EntitySchema(
        schema_version=str((data.get("metadata") or {}).get("schema_version", "")),
        fields=_tuple(data.get("fields")),
        required=_tuple(data.get("required")),
        entity_types=_tuple(data.get("entity_types")),
        enums={k: _tuple(v) for k, v in enums_raw.items()},
        model_proposes=_tuple(classify.get("model_proposes")),
        deterministic=_tuple(classify.get("deterministic")),
        clamp={k: int(v) for k, v in (classify.get("clamp") or {}).items()},
        max_tags=int(classify.get("max_tags", 5)),
        defaults={k: str(v) for k, v in (data.get("defaults") or {}).items()},
    )
