"""Rigor Rail chain engine — one run is one traversal of the artifact chain.

    CanonicalInput -> (one successor per lifecycle stage) -> OutcomeRecord

This is a *traversal function*, not a coordinator: it walks a pack's ordered stage list,
gates each stage with the deterministic rigor library (Primitive 2), and records the walk
as an append-only, provenance-stamped artifact chain (Primitives 3 & 4). There is no
``status`` field and no orchestrator — a finished analysis's state is DERIVED by replaying
the accumulated facts off the chain (``replay_state``), and a blocked advance is an
append-only event, never a mutation.

Zero domain strings live here (Primitive 1): the stage names come from the pack
(``rules.metadata.stages``), and the per-stage facts are a generic dict supplied by the
caller. The engine only knows the generic shape "walk stages, gate each, append a
successor".

Kind reuse (a spine note, not a spine change): the canonical chain names only five kinds
(``schema.ARTIFACT_KINDS``) and cannot name N arbitrary lifecycle stages. So every stage
reuses the generic ``WorkResult`` kind and carries its ``stage`` name in the payload — no
new artifact kind is introduced. ``succeed()`` deliberately forbids a same-kind link (it
guards the canonical chain order), so the rail's linear stage-to-stage links stamp
provenance directly via ``_advance`` — the same lineage stamping ``succeed`` performs
(predecessor link + inherited source refs + agent/pack version), only without the
forward-kind guard. The terminal ``OutcomeRecord`` is written through ``succeed`` because
that transition IS a canonical one. Everything remains append-only and fully
provenance-stamped; nothing is ever mutated.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple

from omli.artifacts.provenance import Provenance
from omli.artifacts.schema import Artifact, succeed
from omli.rigor import RuleSet, check

# Generic (non-domain) identity stamped into every rail artifact's provenance.
RAIL_AGENT = "RigorRail"

# Every per-stage successor reuses this canonical kind (see module docstring). The stage
# name it represents lives in the payload, so no new artifact kind is ever introduced.
_STAGE_KIND = "WorkResult"
_TERMINAL_KIND = "OutcomeRecord"


@dataclass(frozen=True)
class RailRun:
    """Outcome of one rail traversal. Derived, not stored: there is no status field on any
    artifact — this just reports what the append-only walk produced."""

    status: str  # "completed" | "blocked"
    root_id: str
    stage_ids: Tuple[str, ...] = ()
    outcome_id: Optional[str] = None
    blocked_stage: Optional[str] = None
    blocked_violations: Tuple[str, ...] = ()


def _advance(
    predecessor: Artifact,
    payload: Mapping[str, Any],
    *,
    pack_name: str,
    pack_version: str,
) -> Artifact:
    """Append one linear stage successor of the generic ``WorkResult`` kind.

    Mirrors ``succeed``'s lineage stamping (single predecessor link + inherited source
    refs + agent/pack version) but permits the same-kind link the rail needs to chain N
    stages through a five-kind enum. Still append-only; nothing is mutated.
    """
    provenance = Provenance(
        agent=RAIL_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        predecessor_ids=(predecessor.id,),
        source_refs=tuple(predecessor.provenance.source_refs),
    )
    return Artifact(kind=_STAGE_KIND, payload=payload, provenance=provenance)


def run_rail(
    canonical_input: Artifact,
    stage_facts: Mapping[str, Mapping[str, Any]],
    store,  # ArtifactStore
    *,
    rules: RuleSet,
    bus=None,
) -> RailRun:
    """Walk the pack's lifecycle stages, gating each, appending a successor per pass.

    ``stage_facts`` is caller-supplied: ``stage -> {fact: value}``. The analysis-state is
    accumulated by merging each stage's facts in order; the rigor gate for a stage sees the
    state as it stands once that stage's facts are folded in. On a gate violation the walk
    STOPS: a ``blocked`` event is emitted (stage + violated rule ids) and NO successor is
    written for that stage (nor any OutcomeRecord). On a full pass an ``OutcomeRecord`` is
    appended. State is never held in a field — it is reconstructable from the chain alone
    (see ``replay_state``).
    """

    def emit(name: str, **payload: Any) -> None:
        if bus is not None:
            bus.emit(name, payload)

    pack_name = rules.metadata.catalog_id
    pack_version = rules.metadata.version

    state: dict[str, Any] = {}
    predecessor = canonical_input
    stage_ids: list[str] = []

    for idx, stage in enumerate(rules.metadata.stages):
        facts = dict(stage_facts.get(stage) or {})
        # Fold this stage's asserted facts into a candidate state, then gate. Only a passed
        # gate commits the accumulation and appends the successor (persistence-before-nothing:
        # a blocked stage leaves the store untouched).
        candidate = dict(state)
        candidate.update(facts)

        result = check(stage, candidate, rules=rules)
        if not result.passed:
            violation_ids = tuple(v.rule_id for v in result.violations)
            emit("blocked", stage=stage, violations=list(violation_ids))
            return RailRun(
                status="blocked",
                root_id=canonical_input.id,
                stage_ids=tuple(stage_ids),
                blocked_stage=stage,
                blocked_violations=violation_ids,
            )

        state = candidate
        artifact = _advance(
            predecessor,
            payload={"stage": stage, "seq": idx, "facts": facts},
            pack_name=pack_name,
            pack_version=pack_version,
        )
        store.write(artifact)
        stage_ids.append(artifact.id)
        predecessor = artifact
        emit("wrote", artifact=artifact.id, kind=_STAGE_KIND, stage=stage)

    # Every stage passed — seal the walk with a terminal OutcomeRecord (a canonical
    # transition, so via succeed). It carries the fully accumulated state for convenience;
    # the state remains independently derivable from the per-stage facts on the chain.
    outcome = succeed(
        predecessor,
        _TERMINAL_KIND,
        payload={"stages": list(rules.metadata.stages), "state": dict(state)},
        agent=RAIL_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
    )
    store.write(outcome)
    emit("wrote", artifact=outcome.id, kind=_TERMINAL_KIND)
    emit("completed", root=canonical_input.id, stages=list(stage_ids), outcome=outcome.id)

    return RailRun(
        status="completed",
        root_id=canonical_input.id,
        stage_ids=tuple(stage_ids),
        outcome_id=outcome.id,
    )


def replay_state(store, root_id: str) -> dict[str, Any]:
    """Reconstruct the accumulated analysis-state by walking the chain from the store ALONE.

    Proof of Primitive 3: no in-memory run state is consulted. Starting at ``root_id`` we
    follow the single stage successor at each step, merging each stage's established facts
    in chain order — yielding exactly the state the run accumulated.
    """
    state: dict[str, Any] = {}
    current_id = root_id
    while True:
        nxt: Optional[Artifact] = None
        for successor in store.successors(current_id):
            if successor.kind == _STAGE_KIND:
                nxt = successor
                break
        if nxt is None:
            break
        state.update(dict(nxt.payload.get("facts") or {}))
        current_id = nxt.id
    return state
