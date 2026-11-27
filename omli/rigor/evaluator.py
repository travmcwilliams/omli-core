"""The deterministic rigor evaluator (Primitive 2) — no model calls, pure rule logic.

``check(stage, state, *, rules)`` runs every rule that gates ``stage`` against the analysis
``state`` dict and returns a ``RigorResult``. A rule whose ``applies_when`` guard is not
satisfied is skipped; a rule that applies but whose ``precondition`` fails yields a
``Violation``. ``passed`` is true iff no rule was violated.

This module carries zero domain strings: it evaluates the generic predicate ops only and
reads all field names / stage names / messages from the RuleSet (Primitive 1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Tuple

from .schema import Predicate, RigorRule, RuleSet


@dataclass(frozen=True)
class Violation:
    """A single failed rule: which rule blocked, and the human-readable reason."""

    rule_id: str
    message: str


@dataclass(frozen=True)
class RigorResult:
    """Outcome of a stage's rigor check. ``passed`` is the only control-flow signal.

    Mirrors GateResult in spirit; carries the structured violations so a blocked advance
    can be recorded as an append-only event with its causes intact.
    """

    passed: bool
    violations: Tuple[Violation, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "violations", tuple(self.violations))


def _eval_predicate(pred: Predicate, state: Mapping[str, Any]) -> bool:
    actual = state.get(pred.field)
    op = pred.op
    if op == "eq":
        return actual == pred.value
    if op == "ne":
        return actual != pred.value
    if op == "in":
        return actual in pred.value
    if op == "not_in":
        return actual not in pred.value
    if op == "truthy":
        return bool(actual)
    if op == "falsy":
        return not bool(actual)
    # Unreachable: the schema validated op ∈ OPS at load time.
    raise ValueError(f"unknown predicate op {op!r}")


def _all(preds: Iterable[Predicate], state: Mapping[str, Any]) -> bool:
    return all(_eval_predicate(p, state) for p in preds)


def _rules_for(stage: str, rules: RuleSet | Iterable[RigorRule]) -> Tuple[RigorRule, ...]:
    if isinstance(rules, RuleSet):
        return rules.for_stage(stage)
    return tuple(r for r in rules if r.stage == stage)


def check(stage: str, state: Mapping[str, Any], *, rules: RuleSet | Iterable[RigorRule]) -> RigorResult:
    """Evaluate every gate rule for ``stage`` against ``state`` and return a RigorResult."""
    violations: list[Violation] = []
    for rule in _rules_for(stage, rules):
        # Guard: a rule only applies when its applies_when predicates all hold.
        if rule.applies_when and not _all(rule.applies_when, state):
            continue
        if not _all(rule.precondition, state):
            violations.append(Violation(rule_id=rule.rule_id, message=rule.message))
    return RigorResult(passed=not violations, violations=tuple(violations))
