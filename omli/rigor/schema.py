"""Rules-catalog schema — the typed shape of a rigor rules catalog (Primitive 1).

A ``RuleSet`` is a frozen, immutable-per-version catalog of declarative gate rules. It
mirrors the model-registry pattern: hand-rolled, deliberately strict and LOUD validation
(the project has no zod runtime); catalog is immutable per ``metadata.version``; rules are
named by ``rule_id``.

Everything domain-specific (stage names, state field names, human messages) is DATA read
from the catalog. This module only knows the generic predicate ops — zero domain strings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

import yaml

STATUSES = ("draft", "staging", "production", "deprecated")

# The generic predicate ops. These are structural, not domain terms.
_VALUE_OPS = ("eq", "ne", "in", "not_in")  # require a `value`
_LIST_OPS = ("in", "not_in")               # `value` must be a list
_UNARY_OPS = ("truthy", "falsy")           # take no `value`
OPS = _VALUE_OPS + _UNARY_OPS

_META_REQUIRED = ("catalog_id", "version", "authored_at", "authored_by", "status", "stages")
_RULE_REQUIRED = ("rule_id", "stage", "precondition", "message", "playbook_ref")


@dataclass(frozen=True)
class Predicate:
    """A single declarative test over an analysis-state dict: ``state[field] <op> value``."""

    field: str
    op: str
    value: Any = None

    def __post_init__(self) -> None:
        if self.op not in OPS:
            raise ValueError(f"predicate op must be one of {OPS} (got {self.op!r})")
        if not self.field:
            raise ValueError("predicate requires a non-empty 'field'")


@dataclass(frozen=True)
class RigorRule:
    """One gate rule: within ``stage``, when ``applies_when`` holds, require ``precondition``."""

    rule_id: str
    stage: str
    precondition: Tuple[Predicate, ...]
    message: str
    playbook_ref: str
    applies_when: Tuple[Predicate, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RuleSetMetadata:
    catalog_id: str
    version: str
    authored_at: str
    authored_by: str
    status: str
    stages: Tuple[str, ...]
    description: Optional[str] = None


@dataclass(frozen=True)
class RuleSet:
    """An immutable, validated catalog of rigor rules."""

    metadata: RuleSetMetadata
    rules: Tuple[RigorRule, ...]

    def for_stage(self, stage: str) -> Tuple[RigorRule, ...]:
        return tuple(r for r in self.rules if r.stage == stage)

    def get(self, rule_id: str) -> RigorRule:
        for r in self.rules:
            if r.rule_id == rule_id:
                return r
        raise KeyError(rule_id)

    def ids(self) -> Tuple[str, ...]:
        return tuple(r.rule_id for r in self.rules)

    def __iter__(self):
        return iter(self.rules)


# -- validation helpers ------------------------------------------------------

def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ValueError(message)


def _parse_predicate(data: Any, where: str) -> Predicate:
    _require(isinstance(data, Mapping), f"{where}: each predicate must be a mapping")
    _require("field" in data, f"{where}: predicate missing 'field'")
    _require("op" in data, f"{where}: predicate missing 'op'")
    op = str(data["op"])
    _require(op in OPS, f"{where}: op must be one of {OPS} (got {op!r})")
    has_value = "value" in data and data["value"] is not None
    if op in _UNARY_OPS:
        _require(not has_value, f"{where}: op {op!r} takes no 'value'")
    else:
        _require(has_value, f"{where}: op {op!r} requires a 'value'")
        if op in _LIST_OPS:
            _require(isinstance(data["value"], list), f"{where}: op {op!r} requires a list 'value'")
    return Predicate(field=str(data["field"]), op=op, value=data.get("value"))


def _parse_predicates(data: Any, where: str, *, required: bool) -> Tuple[Predicate, ...]:
    if data is None:
        _require(not required, f"{where}: is required")
        return ()
    _require(isinstance(data, list), f"{where}: must be a list of predicates")
    if required:
        _require(len(data) > 0, f"{where}: must list at least one predicate")
    return tuple(_parse_predicate(p, where) for p in data)


def _parse_rule(data: Mapping[str, Any], stages: Tuple[str, ...]) -> RigorRule:
    _require(isinstance(data, Mapping), "each rule must be a mapping")
    missing = [k for k in _RULE_REQUIRED if k not in data]
    _require(not missing, f"rule missing keys: {', '.join(missing)}")
    rule_id = str(data["rule_id"])
    stage = str(data["stage"])
    _require(stage in stages, f"rule {rule_id!r}: stage {stage!r} not in catalog stages {stages}")
    _require(bool(str(data["message"]).strip()), f"rule {rule_id!r}: message must be non-empty")
    return RigorRule(
        rule_id=rule_id,
        stage=stage,
        precondition=_parse_predicates(data["precondition"], f"rule {rule_id!r} precondition", required=True),
        applies_when=_parse_predicates(data.get("applies_when"), f"rule {rule_id!r} applies_when", required=False),
        message=str(data["message"]).strip(),
        playbook_ref=str(data["playbook_ref"]),
    )


def parse_rules(data: Mapping[str, Any]) -> RuleSet:
    """Validate a catalog mapping and build an immutable RuleSet. Raises loudly on any fault."""
    _require(isinstance(data, Mapping), "rules catalog must be a mapping at top level")
    meta = data.get("metadata")
    _require(isinstance(meta, Mapping), "catalog missing 'metadata' mapping")
    missing = [k for k in _META_REQUIRED if k not in meta]
    _require(not missing, f"catalog metadata missing keys: {', '.join(missing)}")
    _require(str(meta["status"]) in STATUSES, f"catalog status must be one of {STATUSES}")

    stages_raw = meta["stages"]
    _require(isinstance(stages_raw, list) and stages_raw, "catalog metadata.stages must be a non-empty list")
    stages = tuple(str(s) for s in stages_raw)
    _require(len(set(stages)) == len(stages), "catalog metadata.stages must not repeat a stage")

    rules_data = data.get("rules")
    _require(isinstance(rules_data, list) and rules_data, "catalog must list at least one rule")

    rules = tuple(_parse_rule(r, stages) for r in rules_data)
    seen: set[str] = set()
    for r in rules:
        _require(r.rule_id not in seen, f"duplicate rule_id {r.rule_id!r} in catalog")
        seen.add(r.rule_id)

    metadata = RuleSetMetadata(
        catalog_id=str(meta["catalog_id"]),
        version=str(meta["version"]),
        authored_at=str(meta["authored_at"]),
        authored_by=str(meta["authored_by"]),
        status=str(meta["status"]),
        stages=stages,
        description=(str(meta["description"]) if meta.get("description") else None),
    )
    return RuleSet(metadata=metadata, rules=rules)


def load_rules(path: str | Path) -> RuleSet:
    """Load and validate a rigor rules catalog from YAML."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return parse_rules(data)
