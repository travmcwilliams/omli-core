"""Manual project priority — the user's hand-picked order of which projects OMLi works
on first, set by dragging/clicking icons on the floor (the sparkling priority chain).

A small mutable JSON file (``var/project_priority.json``), like the Up-Next pool: UI state
that changes, not an append-only artifact. The autorun orchestrator reads it to float the
prioritised projects to the FRONT of its otherwise risk-ordered pass — so the chain the
user draws on the stage actually drives what OMLi works on next. Unknown/duplicate ids are
dropped; a project not in the chain keeps its risk position behind the pinned ones.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import List, Optional

_FILE = Path(__file__).resolve().parents[2] / "var" / "project_priority.json"
_LOCK = threading.RLock()


def get_priority() -> List[str]:
    """The saved priority order (highest first), or [] if none set."""
    with _LOCK:
        try:
            data = json.loads(_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    return [str(x) for x in data] if isinstance(data, list) else []


def set_priority(ids) -> List[str]:
    """Persist an ordered, de-duplicated priority list. Returns what was written."""
    order: List[str] = []
    seen: set[str] = set()
    for x in ids or []:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            order.append(s)
    with _LOCK:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps(order, indent=2), encoding="utf-8")
    return order


def apply_priority(order: List[str], priority: Optional[List[str]] = None) -> List[str]:
    """Reorder `order` so prioritised ids lead (in priority order), the rest unchanged.

    Pure — the orchestrator passes its risk order in and gets a priority-first order out.
    Prioritised ids absent from `order` are ignored (a project must exist to be worked).
    """
    priority = priority if priority is not None else get_priority()
    present = set(order)
    front = [p for p in priority if p in present]
    frontset = set(front)
    rest = [p for p in order if p not in frontset]
    return front + rest
