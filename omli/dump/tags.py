"""Read the Tag Registry (the third universal config registry) READ-ONLY for the dump zone.

The controlled tag vocabulary lives in `packs/tag_registry.example.yaml` and is owned by the
Tag Registry (schema: docs/design/tag-registry.md). Its loader + Tag Suggest Gate are phase-B
and not built here — this module deliberately builds NO `omli/tags/` code and NEVER writes the
registry. It only:
  * lists the already-approved tag_ids (the closed set a stamp's Tags_Terms may draw from), and
  * offers a deterministic match_hints overlap score to seed suggestions.

SWAPPED 2026-07-07 (Loop 2): the gate landed — suggestions now route through
`omli/tags/gate.py` (auto/ask actions surface, drops don't) over the validated
`omli/tags/schema.py` registry. This module stays read-only and degrades to an empty
view on a missing/malformed registry (a drop always yields a valid stamp); the legacy
overlap scorer remains only as the fallback for views constructed directly in tests.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_REGISTRY = _ROOT / "packs" / "tag_registry.example.yaml"
_WORD = re.compile(r"[a-z0-9][a-z0-9._-]+")


@dataclass(frozen=True)
class TagRegistryView:
    registry_version: str
    tag_ids: tuple[str, ...]
    _hints: dict[str, tuple[str, ...]]      # tag_id -> its match_hints (lowered)
    _registry: Any = None                   # validated omli.tags.TagRegistry when loaded

    def suggest(self, text: str, *, k: int = 5, context: str = "") -> list[str]:
        """Tag ids the real gate would surface (auto+ask), most-confident first.

        ``context`` is optional retrieval NEIGHBOR text (titles/snippets of related
        items) used only to RANK the closed registry set — it can lift an approved
        tag into the ask band but never auto-apply one and never add one (Primitive 5;
        see :func:`omli.tags.gate.context_scores` for the cap).

        Falls back to the legacy overlap rule when no validated registry is attached
        (views constructed directly, e.g. in tests)."""
        if self._registry is not None:
            from omli.tags.gate import context_scores, suggest_tags
            extra = context_scores(context, self._registry) if context else None
            return [d.tag_id for d in suggest_tags(text or "", self._registry,
                                                   extra_scores=extra)][:k]
        hay = (text or "").lower()
        ctx = (context or "").lower()
        if not hay and not ctx:
            return []
        scored: list[tuple[int, str]] = []
        for tag_id, hints in self._hints.items():
            direct = sum(1 for h in hints if h and h in hay)
            neighbor = sum(1 for h in hints if h and h in ctx) if ctx else 0
            score = direct * 2 + min(neighbor, 2)   # own text dominates; context ranks
            if score:
                scored.append((score, tag_id))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [tag_id for _, tag_id in scored[:k]]


def load_registry_view(path: str | Path | None = None) -> TagRegistryView:
    """Load the validated tag catalog read-only; missing/malformed -> empty view (no-op)."""
    p = Path(path) if path else _DEFAULT_REGISTRY
    if not p.exists():
        return TagRegistryView("", (), {})
    try:
        from omli.tags import load_tag_registry
        reg = load_tag_registry(p)
    except (ValueError, yaml.YAMLError, OSError):
        return TagRegistryView("", (), {})   # dump zone degrades; never crashes a drop
    ids = reg.active_ids()
    hints = {t.tag_id: tuple(h.lower() for h in t.match_hints)
             for t in reg.tags.values() if t.status == "active"}
    return TagRegistryView(reg.registry_version, ids, hints, reg)
