"""Checkpoint a brainstorming board into the shared append-only artifact store.

"Save the board at certain points, with reasoning and RAG" expressed in AIMLi terms:
each checkpoint appends an immutable, provenance-stamped chain to var/artifacts.jsonl —

    CanonicalInput (board snapshot)
        -> Spec            (build_spec: the Claude-ready handoff text)
        -> DecisionRecord  (recommend(): board-aware, RAG-grounded next ideas)

The gate sandwich lives inside recommend() (anchor/dedup/retrieve before the model;
schema/relation/glyph validation + offline fallback after), so no LLM is the first or
last decision-maker here (Primitive 2). Nothing is mutated: a changed board writes a
NEW checkpoint linked to the previous one (Primitive 4); an unchanged board is deduped
by content hash and writes nothing (the store alone answers "did this change?", P3).

This is additive — the legacy mutable working draft (omli.mindmap.store.save_map) is the
scratch copy; a checkpoint is the sealed, auditable snapshot.
"""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from omli.artifacts import ArtifactStore, ModelRef, Provenance, new_artifact
from omli.artifacts.schema import succeed
from omli.mindmap.expand import Generate
from omli.mindmap.models import MindMap
from omli.mindmap.recommend import recommend
from omli.mindmap.spec import build_spec
from omli.packs.loader import load_pack

_REPO = Path(__file__).resolve().parents[2]
_PACK_PATH = _REPO / "packs" / "mindmap.yaml"

# Deterministic producers (no model call); the recommend() engine names itself for its
# own artifact so provenance distinguishes the snapshot/spec from the RAG suggestions.
_SNAPSHOT_AGENT = "MindmapCheckpointer"
_RECOMMENDER_AGENT = "MindmapRecommender"


@lru_cache(maxsize=1)
def _pack_identity() -> tuple[str, str]:
    """(name, version) stamped into every checkpoint artifact's provenance (Primitive 1)."""
    pack = load_pack(_PACK_PATH)
    return pack.name, pack.version


def _local_model_ref(model_id: str, served_model_id: Optional[str] = None) -> ModelRef:
    """A truthful ModelRef for the mind-map's unregistered local model seam.

    The board recommender calls a local model by a moving tag (e.g. "llama3.1:8b"),
    not a sha256-pinned registry entry, so provenance records exactly that: the tag as
    identity, no registry version, and ``reproducible=False`` — a moving tag is, by the
    registry's own rule, not reproducible. It is enough for an auditor to see *which*
    model produced the suggestions and that it was not pinned.
    """
    return ModelRef(
        model_id=model_id,
        registry_version="unregistered",
        pin=model_id,
        quant=None,
        reproducible=False,
        served_model_id=served_model_id or model_id,
    )


def _gate_model_provenance(rec_source: str, model_ref: Optional[ModelRef]) -> None:
    """Deterministic post-call gate: a model-produced artifact must name its model.

    Enforces "an agent can't cover its tracks" (Primitive 5) at the emission boundary —
    the DecisionRecord may carry a ``model_ref`` if and only if a model actually produced
    it (``rec_source == "ollama"``). Runs before anything is written; raises on violation.
    """
    produced_by_model = rec_source == "ollama"
    if produced_by_model and model_ref is None:
        raise ValueError(
            "model-produced DecisionRecord must carry a model_ref (audit trail)"
        )
    if not produced_by_model and model_ref is not None:
        raise ValueError(
            f"non-model DecisionRecord (source={rec_source!r}) must not claim a model_ref"
        )


def _board_hash(board: MindMap) -> str:
    """Stable content fingerprint of the board (ignores nothing — full snapshot)."""
    blob = json.dumps(board.to_dict(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _board_source_ref(board: MindMap) -> str:
    return f"mindmap:{board.id}"


def _latest_checkpoint(store: ArtifactStore, board: MindMap):
    """The most recent CanonicalInput for this board id, or None (for version lineage)."""
    ref = _board_source_ref(board)
    prior = [a for a in store.by_kind("CanonicalInput") if ref in a.provenance.source_refs]
    return prior[-1] if prior else None


def list_checkpoints(map_id: str, *, store_path: str | Path) -> list[dict[str, Any]]:
    """The checkpoint lineage for a board, oldest first (read-only; answered from the store).

    Each entry: {checkpoint_id, created_at, board_hash, predecessor_id, spec_id,
    decision_id, suggestion_count, rec_source}.
    """
    store = ArtifactStore.from_log(Path(store_path))
    ref = f"mindmap:{map_id}"
    out: list[dict[str, Any]] = []
    for ci in store.by_kind("CanonicalInput"):
        if ref not in ci.provenance.source_refs:
            continue
        spec = next((s for s in store.successors(ci.id) if s.kind == "Spec"), None)
        decision = None
        if spec is not None:
            decision = next(
                (d for d in store.successors(spec.id) if d.kind == "DecisionRecord"), None
            )
        out.append({
            "checkpoint_id": ci.id,
            "created_at": ci.created_at,
            "board_hash": ci.payload.get("board_hash"),
            "predecessor_id": (ci.provenance.predecessor_ids or (None,))[0],
            "spec_id": spec.id if spec else None,
            "decision_id": decision.id if decision else None,
            "suggestion_count": len(decision.payload.get("suggestions", [])) if decision else 0,
            "rec_source": decision.payload.get("rec_source") if decision else None,
        })
    return out


def checkpoint_payload(map_id: str, checkpoint_id: str, *, store_path: str | Path) -> dict[str, Any]:
    """The board snapshot stored in one checkpoint, for recovering a lost working draft.

    Read-only and answered from the store alone (Primitive 3). Raises KeyError when the
    id is not a checkpoint of THIS board, so a caller cannot read across boards by
    guessing an artifact id.

    Note what this deliberately does NOT do: it does not append anything. Restoring is a
    working-draft operation — the draft is the mutable scratch copy, and the checkpoint
    chain already holds the snapshot being restored, so re-appending it would be
    redundant. It is also structurally impossible: checkpoint_board() dedups by board
    hash, so re-checkpointing a restored board is a no-op by design (P4 dedup gate). The
    chain answers "what did the board look like at T?"; the draft answers "what is it
    now?" Neither is mutated by a restore.
    """
    store = ArtifactStore.from_log(Path(store_path))
    ref = f"mindmap:{map_id}"
    for ci in store.by_kind("CanonicalInput"):
        if ci.id == checkpoint_id and ref in ci.provenance.source_refs:
            return dict(ci.payload)
    raise KeyError(f"{checkpoint_id} is not a checkpoint of board {map_id}")


def restore_working_draft(map_id: str, checkpoint_id: str, *, store_path: str | Path) -> dict[str, Any]:
    """Overwrite the board's mutable working draft with a checkpoint's snapshot.

    Returns {"map_id", "checkpoint_id", "board"}. The checkpoint chain is untouched —
    only the scratch draft moves (see checkpoint_payload for why that is the correct
    seam). The restored draft is byte-identical to the snapshot apart from the
    checkpoint-only ``board_hash`` bookkeeping key, which is not part of a board.
    """
    from omli.mindmap.store import save_map

    payload = checkpoint_payload(map_id, checkpoint_id, store_path=store_path)
    board = {k: v for k, v in payload.items() if k != "board_hash"}
    board["id"] = map_id                      # a restore never forks the board identity
    saved_id = save_map(board)
    return {"map_id": saved_id, "checkpoint_id": checkpoint_id, "board": board}


def checkpoint_board(
    board: MindMap,
    *,
    store_path: str | Path,
    run_recommend: bool = True,
    focus_id: Optional[str] = None,
    generate: Optional[Generate] = None,
    model_id: Optional[str] = None,
    root=None,
) -> dict[str, Any]:
    """Append a board checkpoint (snapshot -> spec -> recommendation) to the store.

    Returns a summary dict:
        {"created": bool, "checkpoint_id", "spec_id", "decision_id",
         "predecessor_id", "board_hash", "suggestions", "rec_source"}

    `created` is False (and nothing is written) when the board is byte-identical to its
    last checkpoint — the dedup gate (Primitive 3). The returned ids then point at the
    existing checkpoint so callers can still link to it.
    """
    pack_name, pack_version = _pack_identity()
    store = ArtifactStore.from_log(Path(store_path))
    board_hash = _board_hash(board)
    hash_ref = f"boardhash:{board_hash}"

    # --- pre-gate: dedup an unchanged board against the store (no churn) -------------
    existing = next(
        (a for a in store.by_kind("CanonicalInput") if hash_ref in a.provenance.source_refs),
        None,
    )
    if existing is not None:
        succs = store.successors(existing.id)
        spec = next((s for s in succs if s.kind == "Spec"), None)
        decision = None
        if spec is not None:
            decision = next(
                (d for d in store.successors(spec.id) if d.kind == "DecisionRecord"), None
            )
        return {
            "created": False,
            "checkpoint_id": existing.id,
            "spec_id": spec.id if spec else None,
            "decision_id": decision.id if decision else None,
            "predecessor_id": (existing.provenance.predecessor_ids or (None,))[0],
            "board_hash": board_hash,
            "suggestions": [],
            "rec_source": None,
        }

    # --- 1) immutable board snapshot, linked to the prior checkpoint -----------------
    predecessor = _latest_checkpoint(store, board)
    snapshot_prov = Provenance(
        agent=_SNAPSHOT_AGENT,
        pack_name=pack_name,
        pack_version=pack_version,
        predecessor_ids=(predecessor.id,) if predecessor is not None else (),
        source_refs=(_board_source_ref(board), hash_ref),
    )
    snapshot_payload = dict(board.to_dict())
    snapshot_payload["board_hash"] = board_hash
    checkpoint = store.write(new_artifact("CanonicalInput", snapshot_payload, snapshot_prov))

    # --- 2) Spec: the Claude-ready handoff text -------------------------------------
    spec = store.write(
        succeed(
            checkpoint,
            "Spec",
            {"text": build_spec(board)},
            agent=_SNAPSHOT_AGENT,
            pack_name=pack_name,
            pack_version=pack_version,
        )
    )

    # --- 3) DecisionRecord: board-aware, RAG-grounded recommendations ---------------
    suggestions: list[dict[str, Any]] = []
    rec_source: Optional[str] = None
    decision = None
    if run_recommend:
        rec = recommend(
            board, focus_id=focus_id, generate=generate, model_id=model_id, root=root
        )
        suggestions = rec["suggestions"]
        rec_source = rec["source"]
        retrieved = rec.get("retrieved", [])
        # post-call gate: stamp the model that produced the suggestions (or nothing, when
        # the deterministic offline fallback ran), then enforce the invariant before emit.
        model_ref = (
            _local_model_ref(rec["model_id"]) if rec_source == "ollama" else None
        )
        _gate_model_provenance(rec_source, model_ref)
        reasoning = (
            f"Recommendations for board '{board.name}' ({len(board.nodes)} nodes, "
            f"{len(board.edges)} edges); grounded in {len(retrieved)} OMLi corpus "
            f"snippet(s) via retrieval; model source={rec_source}; "
            f"{len(suggestions)} new idea(s) after board dedup."
        )
        source_refs = tuple(
            s["source"] for s in retrieved if isinstance(s, dict) and s.get("source")
        )
        decision = store.write(
            succeed(
                spec,
                "DecisionRecord",
                {
                    "suggestions": suggestions,
                    "retrieved": retrieved,
                    "rec_source": rec_source,
                    "reasoning": reasoning,
                },
                agent=_RECOMMENDER_AGENT,
                pack_name=pack_name,
                pack_version=pack_version,
                extra_source_refs=source_refs,
                model_ref=model_ref,
            )
        )

    return {
        "created": True,
        "checkpoint_id": checkpoint.id,
        "spec_id": spec.id,
        "decision_id": decision.id if decision is not None else None,
        "predecessor_id": predecessor.id if predecessor is not None else None,
        "board_hash": board_hash,
        "suggestions": suggestions,
        "rec_source": rec_source,
    }
