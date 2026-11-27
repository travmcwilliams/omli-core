"""One conversation round = one gated pass through the artifact chain.

A round: writes a CanonicalInput (linked back to the previous round's WorkResult), pre-gates
it, derives a Spec and a DecisionRecord, asks the two injected *producers* to emit their
series (the tool calls — gated), runs the deterministic verification gate over them, post-
gates the result, and writes a WorkResult carrying `conversation_id` + `verification`. When
the verification passes it also writes the terminal OutcomeRecord; otherwise the round ends
open and the driver runs another one.

Domain-free (Primitive 1): the producers are injected callables and every column/label
comes from the pack. The gate sandwich (Primitive 2) wraps the producer/verify step; state
is only ever the artifacts written here (Primitives 3 & 4).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Optional

from omli.artifacts.provenance import Provenance
from omli.artifacts.schema import Artifact, succeed
from omli.conversation.config import ConversationConfig
from omli.conversation.series import load_series
from omli.conversation.verify import verify_series
from omli.gates.post import PostGate
from omli.gates.pre import PreGate

# A producer takes (round_index, last_work_result) and returns a path to a CSV it wrote.
Producer = Callable[[int, Optional[Artifact]], str]

_AGENT = "Conversation"


def run_round(
    cfg: ConversationConfig,
    store,
    *,
    conversation_id: str,
    round_index: int,
    last: Optional[Artifact],
    produce_candidate: Producer,
    produce_reference: Producer,
    bus=None,
) -> Artifact:
    """Run one round and return its WorkResult (the artifact the predicate reads)."""

    def emit(name: str, **payload: Any) -> None:
        if bus is not None:
            bus.emit(name, payload)

    pack, ver = cfg.pack_id, cfg.pack_version
    cand_sig = cfg.signal("candidate_signal")
    ref_sig = cfg.signal("reference_signal")

    # 1) Round request — a fresh CanonicalInput linked back to the prior round (cross-round
    #    chaining lives in provenance, since the 5-kind chain cannot itself loop).
    preds = (last.id,) if last is not None else ()
    req = Artifact(
        kind="CanonicalInput",
        payload={
            "conversation_id": conversation_id,
            "round": round_index,
            "intent": "verify_candidate_against_reference",
            "candidate": cand_sig.get("description"),
            "reference": ref_sig.get("description"),
        },
        provenance=Provenance(
            agent=_AGENT, pack_name=pack, pack_version=ver, predecessor_ids=preds
        ),
    )
    store.write(req)
    emit("canonical_in", artifact=req.id, round=round_index)

    # 2) PRE-GATE — never run producers on an empty/out-of-scope request.
    emit("pre_gate", artifact=req.id)
    pre = PreGate().check(req)
    if not pre.passed:
        emit("blocked_pre", artifact=req.id, reason=pre.reason)
        return _open_workresult(
            store, req, conversation_id, round_index, pack, ver,
            verification=verify_series([], [], thresholds=cfg.predicate),
            produce_error=f"pre_gate: {pre.reason}", emit=emit,
        )

    # 3) Spec — normalize what the round will compare.
    spec = succeed(
        req, "Spec",
        {
            "conversation_id": conversation_id, "round": round_index, "scope": "in-scope",
            "candidate_date_field": cand_sig.get("date_field", "date"),
            "candidate_value_field": cand_sig.get("value_field"),
            "reference_date_field": ref_sig.get("date_field", "date"),
            "reference_value_field": ref_sig.get("value_field"),
        },
        agent=_AGENT, pack_name=pack, pack_version=ver,
    )
    store.write(spec)
    emit("wrote", artifact=spec.id, kind="Spec")

    # 4) DecisionRecord — which producers this round routes to.
    decision = succeed(
        spec, "DecisionRecord",
        {
            "conversation_id": conversation_id, "round": round_index,
            "candidate_producer": cand_sig.get("builder"),
            "reference_producer": ref_sig.get("scraper"),
        },
        agent=_AGENT, pack_name=pack, pack_version=ver,
    )
    store.write(decision)
    emit("routed", artifact=decision.id)

    # 5) TOOL CALLS (gated) — produce both series, then verify deterministically.
    emit("model_call", artifact=decision.id, model=ref_sig.get("scraper"))
    produce_error: Optional[str] = None
    candidate: list = []
    reference: list = []
    candidate_ref: Optional[dict] = None
    reference_ref: Optional[dict] = None
    try:
        cand_path = produce_candidate(round_index, last)
        candidate_ref = _data_ref(cand_path)
        ref_path = produce_reference(round_index, last)
        reference_ref = _data_ref(ref_path)
        candidate = load_series(
            cand_path,
            date_col=cand_sig.get("date_field", "date"),
            value_col=cand_sig.get("value_field"),
        )
        reference = load_series(
            ref_path,
            date_col=ref_sig.get("date_field", "date"),
            value_col=ref_sig.get("value_field"),
        )
    except Exception as exc:  # producer/loader failure is data, not a crash — record it.
        produce_error = f"{type(exc).__name__}: {exc}"

    metrics = verify_series(candidate, reference, thresholds=cfg.predicate)

    # 6) POST-GATE — the verification block must be present before it can be written.
    post = PostGate().check(
        {"verification": json.dumps(metrics)}, required_fields=("verification",)
    )
    emit(
        "post_gate", artifact=decision.id, verified=metrics["verified"],
        n_overlap=metrics["n_overlap"], passed=post.passed,
    )

    return _open_workresult(
        store, decision, conversation_id, round_index, pack, ver,
        verification=metrics, produce_error=produce_error, emit=emit,
        candidate_ref=candidate_ref, reference_ref=reference_ref,
    )


def _data_ref(path) -> dict:
    """Chain-addressable pointer to producer output: bulk bytes stay on disk,
    the chain records only path + a streamed sha256 (the bridge's data_sig pattern)."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return {"path": str(path), "sha256": h.hexdigest()}


def _open_workresult(
    store, predecessor, conversation_id, round_index, pack, ver, *,
    verification, produce_error, emit, candidate_ref=None, reference_ref=None,
) -> Artifact:
    """Write the round's WorkResult and, only if verified, the terminal OutcomeRecord."""
    work = succeed(
        predecessor, "WorkResult",
        {
            "conversation_id": conversation_id, "round": round_index,
            "verification": verification, "produce_error": produce_error,
            "candidate_ref": candidate_ref, "reference_ref": reference_ref,
            "n_candidate": verification["n_candidate"],
            "n_reference": verification["n_reference"],
        },
        agent=_AGENT, pack_name=pack, pack_version=ver,
    )
    store.write(work)
    emit("wrote", artifact=work.id, kind="WorkResult", verified=verification["verified"])

    if verification["verified"]:
        out = succeed(
            work, "OutcomeRecord",
            {"conversation_id": conversation_id, "status": "goal_reached",
             "verification": verification},
            agent=_AGENT, pack_name=pack, pack_version=ver,
        )
        store.write(out)
        emit("shipped", artifact=out.id, kind="OutcomeRecord", status="goal_reached")
    return work
