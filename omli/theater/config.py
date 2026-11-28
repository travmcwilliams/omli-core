"""Load a theater pack (data) into an immutable config — the only domain seam.

Like ``packs/conversation_sentiment.yaml``, a theater pack is *data*: the negotiation
goal, the three participants (two agents + the Mind), the system prompts and templates,
the convergence thresholds, and the stopping policy. This loader knows the generic
*shape* of a theater pack but nothing about any specific negotiation — every vertical
string (the goal text, the agents' personas, the Mind's framing template) is read back
as opaque data (Primitive 1).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

import yaml

# omli/theater/config.py -> parents[2] == repo root.
_OMLI_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PACK_DIR = _OMLI_ROOT / "packs"

_META_REQUIRED = ("pack_id", "pack_version", "status")
_TOP_REQUIRED = ("metadata", "goal", "participants", "predicate", "policy")
# The three roles a theater pack must name. "mind" is the mediator/negotiator.
_PARTICIPANT_ROLES = ("agent_a", "agent_b", "mind")


@dataclass(frozen=True)
class TheaterConfig:
    """An immutable theater pack. Typed accessors for the generic fields; everything
    domain-specific stays as opaque read-only mappings so core never depends on a
    negotiation's vocabulary."""

    pack_id: str
    pack_version: str
    status: str
    goal: Mapping[str, Any]
    participants: Mapping[str, Any]
    predicate: Mapping[str, float]
    policy: Mapping[str, Any]
    raw: Mapping[str, Any]

    @property
    def max_rounds(self) -> Optional[int]:
        """The stopping bound; None means unbounded (the convergence gate must then stop it)."""
        value = self.policy.get("max_rounds")
        return None if value is None else int(value)

    @property
    def human_interruptible(self) -> bool:
        return bool(self.policy.get("human_interruptible", True))

    @property
    def goal_text(self) -> str:
        return str(self.goal.get("summary", "")).strip()

    def participant(self, role: str) -> Mapping[str, Any]:
        """Read one participant block ('agent_a' | 'agent_b' | 'mind') as opaque data."""
        block = self.participants.get(role) or {}
        if not isinstance(block, Mapping):
            raise ValueError(f"theater pack {self.pack_id}: participant {role!r} must be a mapping")
        return MappingProxyType(dict(block))

    def model_id(self, role: str) -> str:
        """The registry model_id selected for a participant (the only model identity here)."""
        mid = self.participant(role).get("model_id")
        if not mid:
            raise ValueError(f"theater pack {self.pack_id}: participant {role!r} needs a model_id")
        return str(mid)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def load_theater(path: str | Path) -> TheaterConfig:
    """Load and structurally validate a theater pack YAML."""
    p = Path(path)
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"theater pack {p} must contain a mapping at top level")

    missing = [k for k in _TOP_REQUIRED if k not in data]
    if missing:
        raise ValueError(f"theater pack {p} missing required keys: {', '.join(missing)}")

    meta = data.get("metadata")
    if not isinstance(meta, Mapping):
        raise ValueError(f"theater pack {p}: 'metadata' must be a mapping")
    meta_missing = [k for k in _META_REQUIRED if k not in meta]
    if meta_missing:
        raise ValueError(f"theater pack {p}: metadata missing {', '.join(meta_missing)}")

    participants = data.get("participants")
    if not isinstance(participants, Mapping):
        raise ValueError(f"theater pack {p}: 'participants' must be a mapping")
    part_missing = [r for r in _PARTICIPANT_ROLES if r not in participants]
    if part_missing:
        raise ValueError(
            f"theater pack {p}: participants missing {', '.join(part_missing)} "
            f"(a theater pack names exactly: {', '.join(_PARTICIPANT_ROLES)})"
        )

    frozen = _freeze(data)
    return TheaterConfig(
        pack_id=str(meta["pack_id"]),
        pack_version=str(meta["pack_version"]),
        status=str(meta["status"]),
        goal=frozen["goal"],
        participants=frozen["participants"],
        predicate=frozen["predicate"],
        policy=frozen["policy"],
        raw=frozen,
    )
