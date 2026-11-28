"""Load a conversation pack (data) into an immutable config — the only domain seam.

Like packs/bridge_targets.yaml and packs/topology.yaml, a conversation pack is *data*:
the goal text, the two participants, the verification thresholds, the stopping policy, and
opaque per-signal descriptors. This loader knows the generic *shape* of a conversation
pack but nothing about any specific signal — every vertical string (the proxy components,
the scrape topic, db paths) is read back as an opaque mapping (Primitive 1).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping, Optional

import yaml

# omli/conversation/config.py -> parents[2] == repo root (the checkout folder)
_OMLI_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PACK_DIR = _OMLI_ROOT / "packs"

_META_REQUIRED = ("pack_id", "pack_version", "status")
_TOP_REQUIRED = ("metadata", "goal", "participants", "predicate", "policy")


@dataclass(frozen=True)
class ConversationConfig:
    """An immutable conversation pack. Typed accessors for the generic fields; the rest
    stays as opaque read-only mappings so core never depends on a vertical's vocabulary."""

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
        """The stopping bound; None means unbounded (deliberate, see policy.risk)."""
        value = self.policy.get("max_rounds")
        return None if value is None else int(value)

    @property
    def human_interruptible(self) -> bool:
        return bool(self.policy.get("human_interruptible", True))

    def signal(self, key: str) -> Mapping[str, Any]:
        """Read an opaque per-signal descriptor block (e.g. 'candidate_signal') as data."""
        block = self.raw.get(key) or {}
        if not isinstance(block, Mapping):
            raise ValueError(f"conversation pack {self.pack_id}: {key!r} must be a mapping")
        return MappingProxyType(dict(block))


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(v) for v in value)
    return value


def load_conversation(path: str | Path) -> ConversationConfig:
    """Load and structurally validate a conversation pack YAML."""
    p = Path(path)
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"conversation pack {p} must contain a mapping at top level")

    missing = [k for k in _TOP_REQUIRED if k not in data]
    if missing:
        raise ValueError(f"conversation pack {p} missing required keys: {', '.join(missing)}")

    meta = data.get("metadata")
    if not isinstance(meta, Mapping):
        raise ValueError(f"conversation pack {p}: 'metadata' must be a mapping")
    meta_missing = [k for k in _META_REQUIRED if k not in meta]
    if meta_missing:
        raise ValueError(f"conversation pack {p}: metadata missing {', '.join(meta_missing)}")

    frozen = _freeze(data)
    return ConversationConfig(
        pack_id=str(meta["pack_id"]),
        pack_version=str(meta["pack_version"]),
        status=str(meta["status"]),
        goal=frozen["goal"],
        participants=frozen["participants"],
        predicate=frozen["predicate"],
        policy=frozen["policy"],
        raw=frozen,
    )
