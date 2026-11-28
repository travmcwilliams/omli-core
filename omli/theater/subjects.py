"""Bind an advocate seat to a SUBJECT — a project (or component) whose agent debates.

Where ``agents.py`` drops a stance *persona* onto a seat, this drops a *subject* onto it:
seat A becomes "the agent for project «project-a»", seat B "the agent for project «project-b»",
and the Mind mediates between them. It is the same immutable-composition pattern as
``derive_config`` — a NEW config is returned, the published pack is never rewritten (P4), and
the Mind is never bound (it must stay structurally impartial, P2).

Two things make a seat a project's agent:

1. Identity — the seat's ``system`` prompt is reframed to argue *as* that project (this module,
   from a domain-free template; the project id + a short descriptor are passed in as data, so
   core names no concrete project — P1).
2. Grounding — a live per-turn retrieval provider (built by the viz layer from the project's
   path) is handed to ``round.run_round`` so each turn is anchored in the project's own corpus.
   That provider is NOT part of the config; it travels alongside it.

``subject_kind`` / ``subject_id`` are stamped onto the seat and thereby onto every turn
artifact (``round`` already writes ``role`` into provenance), so which project sat in each seat
is reconstructable from the store alone (P3/P4).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping, Optional

from omli.theater.config import TheaterConfig

# Domain-free framing: no concrete project is named here — {subject}/{peer}/{descriptor} are
# filled from data at bind time. Kept tight so a small local model stays on-task.
PROJECT_AGENT_SYSTEM = (
    "You are the agent representing the software project «{subject}» in a mediated "
    "negotiation with «{peer}». Argue «{subject}»'s real interests, constraints, roadmap, "
    "and perspective — not a generic position. {descriptor} Ground every point in the "
    "CONTEXT FROM YOUR PROJECT provided each turn; if it doesn't cover something, say so "
    "rather than inventing. Concede fair points and move toward a single agreed next step. "
    "Keep each turn to 2-4 sentences."
)


def _project_seat(base_block: Mapping[str, Any], *, subject: str, peer: str,
                  descriptor: str = "") -> dict[str, Any]:
    """A seat block reframed as ``subject``'s agent (keeps the seat's model + prompt_template)."""
    block = dict(base_block)  # preserve model_id + prompt_template — the seat owns those
    block["system"] = PROJECT_AGENT_SYSTEM.format(
        subject=subject, peer=peer, descriptor=(descriptor or "").strip())
    block["role"] = subject               # stamped into every turn artifact -> provenance
    block["subject_kind"] = "project"
    block["subject_id"] = subject
    block["subject_label"] = subject
    return block


def bind_project_seats(
    cfg: TheaterConfig, *,
    project_a: Optional[str] = None, project_b: Optional[str] = None,
    descriptor_a: str = "", descriptor_b: str = "",
) -> TheaterConfig:
    """Return a new config with seats A/B bound to the given projects; the pack is never written.

    A ``None``/empty project keeps that seat's base advocate. The peer name each seat sees is
    the other seat's bound project (falling back to a neutral label), so each agent knows who it
    is debating. The Mind is never touched.
    """
    peer_a = project_b or "the other project"
    peer_b = project_a or "the other project"
    participants: dict[str, Any] = {
        k: (dict(v) if isinstance(v, Mapping) else v) for k, v in cfg.participants.items()
    }
    if project_a:
        participants["agent_a"] = _project_seat(
            cfg.participant("agent_a"), subject=project_a, peer=peer_a, descriptor=descriptor_a)
    if project_b:
        participants["agent_b"] = _project_seat(
            cfg.participant("agent_b"), subject=project_b, peer=peer_b, descriptor=descriptor_b)

    raw = {**dict(cfg.raw), "participants": participants}
    return replace(cfg, participants=participants, raw=raw)
