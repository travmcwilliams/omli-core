"""Seal a reasoning trace into the shared append-only artifact store (Primitives 3 & 4).

Each run appends an immutable, provenance-stamped chain to var/artifacts.jsonl:

    CanonicalInput (the question + run binding)
        -> Spec            (the reasoning task the model was given)
        -> DecisionRecord  (the produced decision tree + conclusion)

Nothing is mutated: a re-run of the same question writes a NEW chain linked to nothing
(each trace is its own root) — re-reasoning is a new fact, not an edit. The model identity
is stamped into the DecisionRecord's provenance via ModelRef, so a run is reproducible and
drift is detectable. The gate sandwich already ran inside omli.cot.engine.reason, so no
LLM was the first or last decision-maker on this chain (Primitive 2).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from omli.artifacts import ArtifactStore, ModelRef, Provenance, new_artifact
from omli.artifacts.schema import succeed
from omli.cot.models import ThoughtTrace
from omli.packs.loader import load_pack

_REPO = Path(__file__).resolve().parents[2]
_PACK_PATH = _REPO / "packs" / "cot.yaml"
DEFAULT_STORE = _REPO / "var" / "artifacts.jsonl"

_INPUT_AGENT = "CotReasoner"
_REASONER_AGENT = "CotReasoner"


@lru_cache(maxsize=1)
def _pack_identity() -> tuple[str, str]:
    """(name, version) stamped into every trace artifact's provenance (Primitive 1)."""
    pack = load_pack(_PACK_PATH)
    return pack.name, pack.version


def _model_ref(trace: ThoughtTrace) -> Optional[ModelRef]:
    """Stamp the model identity used for this trace (None when no model ran)."""
    if trace.source not in ("model", "offline"):
        return None
    return ModelRef(
        model_id=trace.model,
        registry_version="adhoc",       # POC runs bind provider/model directly, not via registry
        pin=trace.provider,
        quant=None,
        reproducible=(trace.provider == "echo"),
        served_model_id=trace.model,
    )


def record_trace(
    trace: ThoughtTrace,
    *,
    store_path: str | Path = DEFAULT_STORE,
) -> dict[str, Any]:
    """Append the CanonicalInput -> Spec -> DecisionRecord chain for one trace.

    Returns {"checkpoint_id", "spec_id", "decision_id"}.
    """
    pack_name, pack_version = _pack_identity()
    store = ArtifactStore.from_log(Path(store_path))
    source_ref = f"cot:{trace.id}"

    # 1) CanonicalInput — the question, the run's immutable root.
    input_prov = Provenance(
        agent=_INPUT_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        source_refs=(source_ref,),
    )
    canonical = store.write(new_artifact(
        "CanonicalInput",
        {"question": trace.question, "provider": trace.provider, "model": trace.model},
        input_prov,
    ))

    # 2) Spec — the reasoning task handed to the model.
    spec = store.write(succeed(
        canonical,
        "Spec",
        {"text": f"Produce a downward-growing decision tree of reasoning steps for: "
                 f"{trace.question}"},
        agent=_INPUT_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
    ))

    # 3) DecisionRecord — the produced tree + conclusion, model identity stamped.
    decision = store.write(succeed(
        spec,
        "DecisionRecord",
        {
            "nodes": [n.to_dict() for n in trace.nodes],
            "conclusion": trace.conclusion,
            "source": trace.source,
            "reasoning": (f"Decision tree for trace {trace.id}: {len(trace.nodes)} node(s), "
                          f"source={trace.source}, model={trace.provider}:{trace.model}."),
        },
        agent=_REASONER_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        model_ref=_model_ref(trace),
    ))

    return {
        "checkpoint_id": canonical.id,
        "spec_id": spec.id,
        "decision_id": decision.id,
    }


def record_continuation(
    trace: ThoughtTrace,
    *,
    prior_trace_id: str,
    steer: str,
    from_id: str,
    store_path: str | Path = DEFAULT_STORE,
) -> dict[str, Any]:
    """Seal a steered continuation as its own chain, linked back to the prior trace.

    A continuation is a NEW CanonicalInput -> Spec -> DecisionRecord whose provenance
    names the prior trace as a source ref — immutable append-only lineage (Primitive 4),
    never a mutation of the earlier tree. ``trace.nodes`` are the NEW nodes only.
    """
    pack_name, pack_version = _pack_identity()
    store = ArtifactStore.from_log(Path(store_path))
    steer_line = steer.strip() or "(extend the most promising branch)"

    input_prov = Provenance(
        agent=_INPUT_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        source_refs=(f"cot:{trace.id}", f"cot-continues:{prior_trace_id}"),
    )
    canonical = store.write(new_artifact(
        "CanonicalInput",
        {"question": trace.question, "steer": steer, "continues": prior_trace_id,
         "from_node": from_id, "provider": trace.provider, "model": trace.model},
        input_prov,
    ))

    spec = store.write(succeed(
        canonical,
        "Spec",
        {"text": f"Continue the reasoning tree of {prior_trace_id} from node {from_id}, "
                 f"steered by: {steer_line}"},
        agent=_INPUT_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
    ))

    decision = store.write(succeed(
        spec,
        "DecisionRecord",
        {
            "nodes": [n.to_dict() for n in trace.nodes],
            "conclusion": trace.conclusion,
            "source": trace.source,
            "from_node": from_id,
            "reasoning": (f"Continuation of {prior_trace_id}: {len(trace.nodes)} new "
                          f"node(s) from {from_id}, source={trace.source}, "
                          f"steer={steer_line!r}."),
        },
        agent=_REASONER_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        model_ref=_model_ref(trace),
    ))

    return {
        "checkpoint_id": canonical.id,
        "spec_id": spec.id,
        "decision_id": decision.id,
    }
