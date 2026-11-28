"""Human-in-the-loop decision queue — read pending proposals, record human decisions.

This module is pure over the artifact chain (Primitives 3 & 4). It invents no new state
field and no coordinator:

- "Pending" is *derived*: a proposal is a ``Spec`` that has no ``DecisionRecord``
  successor. A producer defers to a human simply by writing a Spec and stopping — it does
  not write the automated routing DecisionRecord that self-deciding flows (the bridge,
  the backlog) write. So the queue holds exactly the proposals a human still owes a call.
- A human decision is an append-only ``DecisionRecord`` *successor* written via
  ``succeed(...)`` — never a mutation of the proposal (Primitive 4). The deciding human's
  username is stamped as the producing agent, so the decider is provably distinct from the
  proposer (Primitive 5). Decisions are final: a second decision on the same Spec is
  refused, because the first successor already answers the state question.

The dashboard records decisions only; it adopts nothing. Downstream actors read approved
decisions from the chain and act on them — honouring "no auto-adoption".

There are no domain strings here. A proposal's *type* (e.g. a model promotion) is read
from a generic ``proposal_kind`` payload field the producer sets; this module only renders
and routes it.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable, Mapping, Optional

from omli.artifacts import Artifact, ArtifactStore, Provenance, new_artifact, succeed

# The two calls a human may record. Kept tiny and closed on purpose.
DECISIONS = ("approved", "rejected")

# Content-hash token stamped on a proposal's source_refs — same gate shape as
# mindmap checkpoint_board (boardhash:…). Re-proposing identical content is a
# no-op write: return the existing pending Spec, notify nothing.
_HASH_PREFIX = "proposalhash:"

NotifyFn = Callable[[Artifact], None]

# pack identity stamped on human-recorded DecisionRecords, so they are distinguishable
# from automated routing DecisionRecords (which carry their producer's pack).
_HUMAN_PACK = "human-review"
_HUMAN_PACK_VERSION = "0.1.0"


def _decision_successors(store: ArtifactStore, spec: Artifact) -> tuple[Artifact, ...]:
    return tuple(s for s in store.successors(spec.id) if s.kind == "DecisionRecord")


def is_pending(store: ArtifactStore, artifact: Artifact) -> bool:
    """True iff ``artifact`` is a Spec awaiting a human call (no DecisionRecord successor)."""
    return artifact.kind == "Spec" and not _decision_successors(store, artifact)


def pending(store: ArtifactStore) -> list[Artifact]:
    """All Specs with no DecisionRecord successor — the human's inbox."""
    return [spec for spec in store.by_kind("Spec") if is_pending(store, spec)]


def _summarize(spec: Artifact) -> str:
    """A one-line human summary, derived generically from the payload."""
    p = spec.payload
    if p.get("proposal_kind") == "model_promotion":
        return (
            f"Promote {p.get('model_id')} → {p.get('new_status')} "
            f"(registry {p.get('new_version')})"
        )
    for key in ("summary", "title", "intent", "task"):
        if p.get(key):
            return str(p[key])
    return f"{spec.provenance.agent} proposal"


def _input_refs(store: ArtifactStore, spec: Artifact) -> list[dict[str, Any]]:
    """The predecessor artifact(s) this proposal derives from (context for the reviewer)."""
    refs: list[dict[str, Any]] = []
    for pid in spec.provenance.predecessor_ids:
        pred = store.get(pid)
        if pred is not None:
            refs.append({"id": pred.id, "kind": pred.kind, "payload": dict(pred.payload)})
    return refs


def proposal_hash(payload: Mapping[str, Any]) -> str:
    """Stable sha256 of the reviewer-facing payload (no timestamps, no ids)."""
    body = {k: v for k, v in dict(payload).items() if k != "content_hash"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _hash_ref(digest: str) -> str:
    return f"{_HASH_PREFIX}{digest}"


def find_pending_by_hash(store: ArtifactStore, digest: str) -> Optional[Artifact]:
    """The pending Spec already carrying this content hash, if any."""
    token = _hash_ref(digest)
    for spec in store.by_kind("Spec"):
        if token in spec.provenance.source_refs and is_pending(store, spec):
            return spec
    return None


def pending_view(store: ArtifactStore) -> list[dict[str, Any]]:
    """Serialize the pending queue for the dashboard, newest first.

    Display-side collapse: one row per content hash so already-written duplicates
    (from before the write-side gate) do not flood the inbox. The durable fix is
    ``propose_review`` refusing a second write.
    """
    out: list[dict[str, Any]] = []
    for spec in pending(store):
        p = dict(spec.payload)
        out.append(
            {
                "id": spec.id,
                "created_at": spec.created_at,
                "agent": spec.provenance.agent,
                "pack_name": spec.provenance.pack_name,
                "pack_version": spec.provenance.pack_version,
                "proposal_kind": p.get("proposal_kind"),  # None => a generic chain proposal
                "summary": _summarize(spec),
                "payload": p,
                "content_hash": p.get("content_hash") or proposal_hash(p),
                "inputs": _input_refs(store, spec),
            }
        )
    out.sort(key=lambda d: d["created_at"], reverse=True)
    seen: set[str] = set()
    collapsed: list[dict[str, Any]] = []
    for item in out:
        key = str(item.get("content_hash") or "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        collapsed.append(item)
    return collapsed


def history_view(store: ArtifactStore, *, limit: int = 100) -> list[dict[str, Any]]:
    """Recently recorded *human* decisions — the audit trail, newest first."""
    recs = [
        rec
        for rec in store.by_kind("DecisionRecord")
        if rec.provenance.pack_name == _HUMAN_PACK
    ]
    recs.sort(key=lambda a: a.created_at, reverse=True)
    view: list[dict[str, Any]] = []
    for rec in recs[:limit]:
        p = dict(rec.payload)
        view.append(
            {
                "id": rec.id,
                "spec_id": p.get("source_spec"),
                "decision": p.get("decision"),
                "decided_by": rec.provenance.agent,
                "rationale": p.get("rationale", ""),
                "proposal_kind": p.get("proposal_kind"),
                "summary": p.get("summary", ""),
                "decided_at": rec.created_at,
            }
        )
    return view


def record_decision(
    store: ArtifactStore,
    spec_id: str,
    *,
    decision: str,
    decided_by: str,
    rationale: str = "",
) -> Artifact:
    """Append a human ``DecisionRecord`` successor to a pending Spec (record-only).

    Raises ValueError if the decision is unknown, the target is missing or not a Spec, the
    decider is unnamed, or the Spec was already decided (append-only: decisions are final).
    """
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}")
    if not decided_by:
        raise ValueError("decided_by (the deciding human) is required")
    spec = store.get(spec_id)
    if spec is None:
        raise ValueError(f"unknown proposal {spec_id!r}")
    if spec.kind != "Spec":
        raise ValueError(f"{spec_id!r} is a {spec.kind}, not a Spec proposal")
    if not is_pending(store, spec):
        raise ValueError(
            f"{spec_id!r} was already decided; decisions are append-only and final"
        )
    record = succeed(
        spec,
        "DecisionRecord",
        {
            "decision": decision,
            "decided_by": decided_by,
            "rationale": rationale,
            "source_spec": spec_id,
            "proposal_kind": spec.payload.get("proposal_kind"),
            "summary": _summarize(spec),
        },
        agent=decided_by,
        pack_name=_HUMAN_PACK,
        pack_version=_HUMAN_PACK_VERSION,
    )
    return store.write(record)


def propose_review(
    store: ArtifactStore,
    *,
    summary: str,
    agent: str,
    pack_name: str,
    pack_version: str,
    payload: Mapping[str, Any] | None = None,
    proposal_kind: str | None = None,
    source_refs: tuple[str, ...] = (),
    notify: bool | NotifyFn = True,
) -> Artifact:
    """Enqueue a generic proposal for human review as a *deferred* Spec.

    Writes a CanonicalInput root and a Spec successor, then stops — no automated
    DecisionRecord — so the Spec surfaces in ``pending()``. This is a proposal *producer*;
    a human still records the call via ``record_decision``. Returns the pending Spec.

    Identical content (same hash of the reviewer-facing payload) is a no-op: the
    existing pending Spec is returned and Slack is not notified again. A genuinely
    new proposal notifies once through the already-merged Slack sender.
    """
    body = dict(payload or {})
    body["summary"] = summary
    if proposal_kind is not None:
        body["proposal_kind"] = proposal_kind
    digest = proposal_hash(body)
    existing = find_pending_by_hash(store, digest)
    if existing is not None:
        return existing
    body["content_hash"] = digest
    refs = tuple(source_refs) + (_hash_ref(digest),)
    root = new_artifact(
        "CanonicalInput",
        {"kind": "review_request", "summary": summary, "content_hash": digest},
        Provenance(
            agent=agent,
            pack_name=pack_name,
            pack_version=pack_version,
            source_refs=refs,
        ),
    )
    store.write(root)
    spec = succeed(
        root,
        "Spec",
        body,
        agent=agent,
        pack_name=pack_name,
        pack_version=pack_version,
    )
    written = store.write(spec)
    if notify is True:
        _notify_new_proposal(written)
    elif callable(notify):
        notify(written)
    return written


def _notify_new_proposal(spec: Artifact) -> None:
    """Best-effort one-shot Slack notice. Never fails the proposal write."""
    try:
        from omli.milestones import load_policy
        from omli.notes.entity import stamp_for_note
        from omli.notes.models import Note
        from omli.notes.send import send_to_slack

        digest = str(spec.payload.get("content_hash") or "")
        project = str(spec.payload.get("project") or "")
        policy = load_policy()
        target = policy.target_for(project)
        note_id = f"proposal-{digest[:16]}" if digest else f"proposal-{spec.id[:12]}"
        title = f"New proposal: {_summarize(spec)}"
        note = Note(
            id=note_id,
            title=title[:200],
            body=str(spec.payload.get("summary") or title),
            project=project,
            entity=stamp_for_note(
                note_id=note_id,
                title=title[:200],
                body=str(spec.payload.get("summary") or title),
                sensitivity=target.sensitivity,
                project=project,
            ),
        )
        send_to_slack(
            note,
            target.connection_id,
            target.channel,
            approve=bool(target.auto_post),
        )
    except Exception:
        return


def propose_promotion(
    store: ArtifactStore,
    *,
    model_id: str,
    new_status: str,
    new_version: str,
    summary: str,
    evidence: Mapping[str, Any] | None = None,
    agent: str = "Governance",
    notify: bool | NotifyFn = True,
) -> Artifact:
    """Enqueue a model-promotion proposal (a governance-typed deferred Spec).

    A convenience over ``propose_review`` that stamps the ``model_promotion`` type and the
    promotion fields a reviewer needs. It does not touch any live registry — adoption stays
    a separate human act after approval (Primitive 5 / no auto-adoption).
    """
    return propose_review(
        store,
        summary=summary,
        agent=agent,
        pack_name="governance",
        pack_version="0.1.0",
        proposal_kind="model_promotion",
        payload={
            "model_id": model_id,
            "new_status": new_status,
            "new_version": new_version,
            "evidence": dict(evidence or {}),
        },
        notify=notify,
    )
