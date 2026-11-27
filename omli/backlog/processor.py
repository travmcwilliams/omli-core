"""Backlog processor — walk every ingested project through OMLi's real agent chain.

The ingest step only records a *fact sheet* per project (a CanonicalInput). This walks
each one through the real chain — Spec → DecisionRecord → WorkResult → OutcomeRecord, with
the PreGate → model → PostGate sandwich and bounded escalation — and persists the
successors back to the SAME append-only store. The work chain's root IS the ingested
CanonicalInput, so successors link to it (Primitive 4).

Idempotent: a project whose chain already reached an OutcomeRecord is skipped.

Generic core (Primitive 1): packs / registry / providers are passed in (loaded from
data); nothing here names a project or a model. An optional EventBus lets a caller stream
the run to the Mind (omli.viz.forward) for live animation.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from omli.agents.base import Agent
from omli.artifacts import ArtifactStore
from omli.events.bus import EventBus
from omli.models.provider import ProviderTable
from omli.models.registry import ModelRegistry
from omli.packs.schema import ModelSelection, Pack

# The chain steps a project's CanonicalInput walks (each produced by its own pack/agent).
STEP_KINDS = ("Spec", "DecisionRecord", "WorkResult", "OutcomeRecord")
# The steps that receive the ROOT CanonicalInput context. These are chain kinds (core
# structure), not domain strings, so the seam guard is unaffected. OutcomeRecord is absent
# deliberately — see the rationale where the retriever is wired below (TTMC S5).
ROOT_CONTEXT_STEPS = ("Spec", "DecisionRecord", "WorkResult")
DEFAULT_STORE = "var/artifacts.jsonl"


def with_model(pack: Pack, model_id: str) -> Pack:
    """Copy `pack` with its base model_selection re-pointed at `model_id` (escalation kept)."""
    sel = pack.model_selection
    if sel is None:
        new_sel: Optional[ModelSelection] = ModelSelection(model_id=model_id)
    else:
        new_sel = dataclasses.replace(sel, model_id=model_id)
    return dataclasses.replace(pack, model_selection=new_sel)


def process_backlog(
    store_path: str | Path,
    registry: ModelRegistry,
    packs: Mapping[str, Pack],
    providers: ProviderTable,
    *,
    bus: Optional[EventBus] = None,
    model_id: Optional[str] = None,
    limit: Optional[int] = None,
    projects: Optional[Iterable[str]] = None,
    force: bool = False,
    on_project_start=None,
    on_project_done=None,
) -> list[dict[str, Any]]:
    """Process pending ingested projects; return one result dict per project.

    `model_id` overrides the base model across all four packs. `on_project_start(project,
    ci)` / `on_project_done(project, result)` are optional hooks (e.g. to stamp the Mind
    forwarder's context or emit a beacon).
    """
    # A real chain run is exactly what the training corpus needs durable events for:
    # enable the sink beside the store (var/events next to var/artifacts.jsonl; a test
    # store in tmp gets a tmp events dir, keeping tests hermetic).
    from omli.events import sink
    if not sink.is_enabled():
        sink.enable(Path(store_path).resolve().parent / "events")
    store = ArtifactStore.from_log(Path(store_path), bus=bus)

    step_packs = {k: packs[k] for k in STEP_KINDS}
    if model_id:
        step_packs = {k: with_model(p, model_id) for k, p in step_packs.items()}
    # Inject each chain's ROOT CanonicalInput context (README / layout / deps / commits /
    # code census) into the steps that reason over real code — not just the one-line spec
    # the linear chain would otherwise carry forward.
    #
    # NOT every step (TTMC S5): the OutcomeRecord step writes a short verdict from its
    # predecessor and never needed the root context. Carrying it there measured 549 input
    # tokens to emit ~20 output tokens — 26.9:1, the worst value in the chain, and ~21% of
    # all spend. Scoping it off is a prompt-size fix, not a model change.
    from omli.agents.retrieval import RootContextRetriever
    retriever = RootContextRetriever(store)
    agents = {k: Agent(step_packs[k], registry, providers, store, bus=bus,
                       retriever=(retriever if k in ROOT_CONTEXT_STEPS else None))
              for k in STEP_KINDS}

    want = set(projects) if projects is not None else None
    # Project fact sheets only — dump-staged intake items also carry a project but are
    # backlog material (omli.intake_backlog), not chain roots.
    inputs = [a for a in store.by_kind("CanonicalInput")
              if a.payload.get("project") and a.payload.get("kind") != "intake_item"]
    if want is not None:
        inputs = [a for a in inputs if a.payload.get("project") in want]
    if limit is not None:
        inputs = inputs[:limit]

    results: list[dict[str, Any]] = []
    for ci in inputs:
        project = ci.payload.get("project")
        if not force and store.is_terminal_done(ci.id):
            results.append({"project": project, "status": "skipped",
                            "reason": "already processed", "root": ci.id})
            continue

        if on_project_start:
            on_project_start(project, ci)

        current = ci
        blocked_at: Optional[str] = None
        for kind in STEP_KINDS:
            out = agents[kind].run(current, kind)
            if out is None:
                blocked_at = kind
                break
            current = out

        if blocked_at:
            result = {"project": project, "status": "blocked",
                      "stage": blocked_at, "root": ci.id}
        else:
            result = {"project": project, "status": "shipped",
                      "outcome": current.id, "root": ci.id,
                      "assessment": current.payload.get("text", "")}
        results.append(result)
        if on_project_done:
            on_project_done(project, result)

    return results
