"""Load + validate the Tag Registry — loud Python validation, immutable per version.

Mirrors ``omli/models/registry.py`` (the registry pattern): fail closed on any
malformed input, expose a frozen view, never write. The dump-zone's read-only
stand-in (``omli/dump/tags.py``) is swapped onto this loader in the next phase-B step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

import yaml

REGISTRY_STATUSES = ("draft", "staging", "production", "deprecated")
TAG_STATUSES = ("active", "draft", "deprecated")
NAMESPACES = ("venture", "theme", "component", "domain", "phase", "risk")
WORK_ITEM_KINDS = ("requirement", "sprint", "project", "conversation", "artifact")

_TAG_ID = re.compile(r"^[a-z]+:[a-z0-9-]+$")
_META_REQUIRED = ("registry_id", "registry_version", "authored_at", "authored_by", "status")


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(f"tag registry: {msg}")


@dataclass(frozen=True)
class AutoApply:
    """Per-tag gate policy: >= threshold auto-applies, [ask_below, threshold) asks."""

    confidence_threshold: float
    ask_below: float


@dataclass(frozen=True)
class Tag:
    tag_id: str
    namespace: str
    display_name: str
    description: str
    status: str
    applies_to: Tuple[str, ...]
    match_hints: Tuple[str, ...] = ()
    members: Tuple[str, ...] = ()
    provenance: Mapping[str, str] | None = None
    auto_apply: Optional[AutoApply] = None


@dataclass(frozen=True)
class TagRegistry:
    registry_id: str
    registry_version: str
    status: str
    tags: Mapping[str, Tag]

    def active_ids(self) -> Tuple[str, ...]:
        return tuple(t.tag_id for t in self.tags.values() if t.status == "active")

    def get(self, tag_id: str) -> Optional[Tag]:
        return self.tags.get(tag_id)


def _parse_auto_apply(raw: Any, tag_id: str) -> Optional[AutoApply]:
    if raw is None:
        return None
    _require(isinstance(raw, Mapping), f"tag {tag_id!r}: auto_apply must be a mapping")
    ct = float(raw.get("confidence_threshold", -1))
    ab = float(raw.get("ask_below", -1))
    _require(0.0 <= ct <= 1.0, f"tag {tag_id!r}: confidence_threshold must be in [0,1]")
    _require(0.0 <= ab <= 1.0, f"tag {tag_id!r}: ask_below must be in [0,1]")
    _require(ab <= ct, f"tag {tag_id!r}: ask_below must be <= confidence_threshold")
    return AutoApply(confidence_threshold=ct, ask_below=ab)


def _parse_tag(raw: Any, path: Path) -> Tag:
    _require(isinstance(raw, Mapping), f"{path}: every tag must be a mapping")
    tag_id = str(raw.get("tag_id", ""))
    _require(bool(_TAG_ID.match(tag_id)),
             f"tag_id {tag_id!r} must match <namespace>:<slug> (lowercase, [a-z0-9-])")
    namespace = str(raw.get("namespace", ""))
    _require(namespace in NAMESPACES,
             f"tag {tag_id!r}: namespace {namespace!r} not one of {NAMESPACES}")
    _require(tag_id.split(":", 1)[0] == namespace,
             f"tag {tag_id!r}: namespace {namespace!r} must match the tag_id prefix")
    _require(bool(raw.get("display_name")) and bool(raw.get("description")),
             f"tag {tag_id!r}: display_name and description are required")
    status = str(raw.get("status", ""))
    _require(status in TAG_STATUSES,
             f"tag {tag_id!r}: status must be one of {TAG_STATUSES}")
    applies = tuple(str(a) for a in (raw.get("applies_to") or ()))
    _require(bool(applies) and all(a in WORK_ITEM_KINDS for a in applies),
             f"tag {tag_id!r}: applies_to must be non-empty and within {WORK_ITEM_KINDS}")
    members = tuple(str(m) for m in (raw.get("members") or ()))
    _require(not members or namespace == "venture",
             f"tag {tag_id!r}: members are venture-only")
    prov = raw.get("provenance")
    return Tag(
        tag_id=tag_id, namespace=namespace,
        display_name=str(raw["display_name"]), description=str(raw["description"]),
        status=status, applies_to=applies,
        match_hints=tuple(str(h) for h in (raw.get("match_hints") or ())),
        members=members,
        provenance={str(k): str(v) for k, v in prov.items()} if isinstance(prov, Mapping) else None,
        auto_apply=_parse_auto_apply(raw.get("auto_apply"), tag_id),
    )


def load_tag_registry(path: str | Path) -> TagRegistry:
    """Load and validate one Tag Registry version. Fails closed; never writes."""
    p = Path(path)
    data: Any = yaml.safe_load(p.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), f"{p}: top level must be a mapping")

    meta = data.get("metadata")
    _require(isinstance(meta, Mapping), f"{p}: missing 'metadata' block")
    for key in _META_REQUIRED:
        _require(bool(meta.get(key)), f"{p}: metadata.{key} is required")
    _require(str(meta["status"]) in REGISTRY_STATUSES,
             f"{p}: metadata.status must be one of {REGISTRY_STATUSES}")

    raw_tags = data.get("tags")
    _require(isinstance(raw_tags, list) and raw_tags, f"{p}: 'tags' must be a non-empty list")
    tags: dict[str, Tag] = {}
    for raw in raw_tags:
        tag = _parse_tag(raw, p)
        _require(tag.tag_id not in tags, f"duplicate tag_id {tag.tag_id!r}")
        tags[tag.tag_id] = tag

    return TagRegistry(
        registry_id=str(meta["registry_id"]),
        registry_version=str(meta["registry_version"]),
        status=str(meta["status"]),
        tags=tags,
    )
