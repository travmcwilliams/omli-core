"""omli.rigor — a generic, deterministic rigor gate over a declarative rules catalog.

This subsystem is the reusable engine both the Rigor Rail and the Method Atlas call to
enforce a methodology playbook. It knows NOTHING about the domain: every stage name, state
field, and human message lives in the pack (e.g. ``packs/ds_methodology.example.yaml``);
the code here only understands the generic predicate ops (eq/ne/in/not_in/truthy/falsy).

It is a deterministic gate (Primitive 2) — no model calls, purely rule-based and testable.
The catalog is immutable per ``metadata.version`` (Primitive 1), validated loudly in Python
in the spirit of the model registry.

Public API:
    load_rules(path)                 -> RuleSet          (load + validate a catalog YAML)
    parse_rules(mapping)             -> RuleSet          (validate an already-parsed mapping)
    check(stage, state, *, rules)    -> RigorResult      (evaluate one stage's gates)
    RigorResult(passed, violations)
    Violation(rule_id, message)
"""

from __future__ import annotations

from .evaluator import RigorResult, Violation, check
from .schema import (
    OPS,
    Predicate,
    RigorRule,
    RuleSet,
    RuleSetMetadata,
    load_rules,
    parse_rules,
)

__all__ = [
    "OPS",
    "Predicate",
    "RigorRule",
    "RuleSet",
    "RuleSetMetadata",
    "RigorResult",
    "Violation",
    "check",
    "load_rules",
    "parse_rules",
]
