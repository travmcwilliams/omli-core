"""Deterministic lesson compaction — group approved lessons, render one successor.

The mechanical half of memory compaction (Loop 1 follow-on): approved lessons in the
pack-named eligible categories are grouped by (project, category) and re-rendered as a
single `Consolidation` per group, written through the Reflector (the only memory
writer). No model call happens here — the rendered text is a pure template reduction
of already-approved lesson text, which is exactly why deterministic consolidations may
auto-supersede while staying human-vetoable (`MemoryStore.revoke`).

Policy (which categories, minimum group size, snippet length) is data in
`packs/compaction.yaml`, never constants here (Primitive 1). Idempotent by
construction: lessons already superseded by a live consolidation are excluded from
grouping, so a second run finds nothing to do.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import yaml

from omli.agents.reflector import Consolidation, Lesson, MemoryStore, Reflector

_REPO = Path(__file__).resolve().parents[2]
COMPACTION_PACK = _REPO / "packs" / "compaction.yaml"


@dataclass(frozen=True)
class CompactionPolicy:
    eligible_categories: Tuple[str, ...] = ()
    min_group: int = 3
    snippet_chars: int = 140


def load_policy(path: Optional[str | Path] = None) -> CompactionPolicy:
    """Load the compaction pack; loud on malformed content, defaults when absent."""
    p = Path(path) if path else COMPACTION_PACK
    if not p.exists():
        return CompactionPolicy()
    doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("lessons"), dict):
        raise ValueError(f"{p}: expected a mapping with a 'lessons' section")
    sec = doc["lessons"]
    cats = sec.get("eligible_categories", [])
    if not isinstance(cats, list) or not all(isinstance(c, str) for c in cats):
        raise ValueError(f"{p}: lessons.eligible_categories must be a list of strings")
    min_group = sec.get("min_group", 3)
    snippet = sec.get("snippet_chars", 140)
    if not isinstance(min_group, int) or min_group < 2:
        raise ValueError(f"{p}: lessons.min_group must be an integer >= 2")
    if not isinstance(snippet, int) or snippet < 20:
        raise ValueError(f"{p}: lessons.snippet_chars must be an integer >= 20")
    return CompactionPolicy(eligible_categories=tuple(cats),
                            min_group=min_group, snippet_chars=snippet)


def _snippet(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] or text[:limit]
    return cut + "…"


def _render(project: str, category: str, group: List[Lesson], limit: int) -> str:
    dates = sorted(l.created_at[:10] for l in group if l.created_at)
    span = f"{dates[0]} → {dates[-1]}" if dates else "undated"
    bullets = " ".join(f"• {_snippet(l.text, limit)}" for l in group)
    return (f"Consolidated {category} memory for {project or 'unscoped'} — distills "
            f"{len(group)} approved lessons ({span}): {bullets}")


def eligible_groups(mem: MemoryStore,
                    policy: CompactionPolicy) -> List[Tuple[str, str, List[Lesson]]]:
    """(project, category, lessons) groups ready to compact under `policy`."""
    superseded = mem.superseded_ids()
    groups: dict[tuple[str, str], List[Lesson]] = {}
    for lesson in mem.approved():
        if lesson.id in superseded or lesson.category not in policy.eligible_categories:
            continue
        groups.setdefault((lesson.project, lesson.category), []).append(lesson)
    return [(proj, cat, ls) for (proj, cat), ls in sorted(groups.items())
            if len(ls) >= policy.min_group]


def run_compaction(mem: MemoryStore, *, actor: str,
                   policy: Optional[CompactionPolicy] = None) -> List[Consolidation]:
    """Compact every eligible group; returns the consolidations written (maybe [])."""
    policy = policy or load_policy()
    reflector = Reflector(mem)
    out: List[Consolidation] = []
    for project, category, group in eligible_groups(mem, policy):
        tags = sorted({t for l in group for t in l.tags})[:8]
        out.append(reflector.consolidate(
            _render(project, category, group, policy.snippet_chars),
            supersedes=tuple(l.id for l in group),
            mode="deterministic", actor=actor,
            project=project, category=category, tags=tuple(tags),
        ))
    return out
