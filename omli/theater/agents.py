"""Load the persona roster (a select-by-id catalog) and compose a persona onto a seat.

The roster (`packs/theater_agents.yaml`) is a versioned, immutable-per-version registry —
the Model Registry pattern applied to debater personas. `load_roster` reads it as opaque
data (Primitive 1); `derive_config` composes a chosen persona onto one of the two advocate
seats of an already-loaded theater pack, returning a NEW config. It never writes the pack
back, so the published negotiation pack stays immutable-per-version.

A persona is seat-agnostic: it carries identity (system prompt, label, colour, stance) but
not a model. The model is a property of the SEAT — seat A runs whatever `model_id` the base
pack names for `agent_a`, seat B for `agent_b` — so a persona pick needs no model-registry
change. The Mind is deliberately absent from the roster: the mediator must stay structurally
impartial (Primitive 2), so `derive_config` never touches it.

The persona id is written onto the seat's `role`, which `omli.theater.round` already stamps
into every turn artifact — so which persona sat in each seat is reconstructable from the
artifact store alone (Primitives 3 & 4), no new provenance plumbing required.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional

import yaml

from omli.theater.config import TheaterConfig

_META_REQUIRED = ("registry_id", "registry_version", "status")
_PERSONA_REQUIRED = ("id", "label", "stance", "color", "system")


@dataclass(frozen=True)
class Persona:
    """One selectable debater identity. Seat-agnostic — carries no model."""

    id: str
    label: str
    stance: str
    color: str
    system: str


@dataclass(frozen=True)
class AgentRoster:
    """An immutable, versioned catalog of personas (select by id)."""

    registry_id: str
    registry_version: str
    status: str
    personas: tuple[Persona, ...]

    def get(self, persona_id: str) -> Optional[Persona]:
        for p in self.personas:
            if p.id == persona_id:
                return p
        return None

    def ids(self) -> tuple[str, ...]:
        return tuple(p.id for p in self.personas)

    def to_view(self) -> list[dict[str, str]]:
        """The dropdown payload for the UI — id/label/colour only, no prompt bodies."""
        return [{"id": p.id, "label": p.label, "color": p.color} for p in self.personas]


def load_roster(path: str | Path) -> AgentRoster:
    """Load and structurally validate the persona roster YAML (fail loud, fail closed)."""
    p = Path(path)
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"persona roster {p} must contain a mapping at top level")

    meta = data.get("metadata")
    if not isinstance(meta, Mapping):
        raise ValueError(f"persona roster {p}: 'metadata' must be a mapping")
    meta_missing = [k for k in _META_REQUIRED if not str(meta.get(k, "")).strip()]
    if meta_missing:
        raise ValueError(f"persona roster {p}: metadata missing {', '.join(meta_missing)}")

    raw_personas = data.get("personas")
    if not isinstance(raw_personas, list) or not raw_personas:
        raise ValueError(f"persona roster {p}: 'personas' must be a non-empty list")

    personas: list[Persona] = []
    seen: set[str] = set()
    for block in raw_personas:
        if not isinstance(block, Mapping):
            raise ValueError(f"persona roster {p}: each persona must be a mapping")
        missing = [f for f in _PERSONA_REQUIRED if not str(block.get(f, "")).strip()]
        if missing:
            pid = block.get("id", "?")
            raise ValueError(f"persona roster {p}: persona {pid!r} missing {', '.join(missing)}")
        pid = str(block["id"])
        if pid in seen:
            raise ValueError(f"persona roster {p}: duplicate persona id {pid!r}")
        seen.add(pid)
        personas.append(Persona(
            id=pid,
            label=str(block["label"]).strip(),
            stance=str(block["stance"]).strip(),
            color=str(block["color"]).strip(),
            system=str(block["system"]).strip(),
        ))

    return AgentRoster(
        registry_id=str(meta["registry_id"]),
        registry_version=str(meta["registry_version"]),
        status=str(meta["status"]),
        personas=tuple(personas),
    )


def _compose_seat(base_block: Mapping[str, Any], roster: AgentRoster, persona_id: str) -> dict[str, Any]:
    """A base seat block with a chosen persona's identity swapped in (model slot kept)."""
    persona = roster.get(persona_id)
    if persona is None:
        raise ValueError(
            f"unknown persona {persona_id!r} (roster {roster.registry_id} "
            f"{roster.registry_version}); known: {', '.join(roster.ids())}"
        )
    block = dict(base_block)                 # keeps model_id + prompt_template from the seat
    block["system"] = persona.system
    block["role"] = persona.id               # stamped into every turn artifact -> provenance
    block["persona_id"] = persona.id
    block["persona_label"] = persona.label
    block["persona_color"] = persona.color
    block["stance"] = persona.stance
    return block


def derive_config(
    cfg: TheaterConfig,
    roster: AgentRoster,
    *,
    agent_a: Optional[str] = None,
    agent_b: Optional[str] = None,
) -> TheaterConfig:
    """Return a new config with the picked personas on seats A/B; the pack is never written.

    A ``None`` (or empty) seat keeps the base pack's own advocate. The Mind is never touched.
    """
    participants: dict[str, Any] = {
        k: (dict(v) if isinstance(v, Mapping) else v) for k, v in cfg.participants.items()
    }
    if agent_a:
        participants["agent_a"] = _compose_seat(cfg.participant("agent_a"), roster, agent_a)
    if agent_b:
        participants["agent_b"] = _compose_seat(cfg.participant("agent_b"), roster, agent_b)

    raw = {**dict(cfg.raw), "participants": participants}
    return replace(cfg, participants=participants, raw=raw)
