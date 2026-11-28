"""Project disposition — the human's "ignore" verbs for the autorun runner.

Two explicit tiers, stored in a small mutable JSON file (``var/project_disposition.json``)
like the priority chain: UI state that changes, not an append-only artifact.

- **muted**       — excluded from the autorun pass entirely (OMLi never works them).
- **deprioritized** — kept in the pass but pushed to the BACK (worked only after everything else).

Pure ``apply_disposition(order)`` drops muted ids and sends deprioritized ids to the tail,
preserving relative order otherwise. It composes with ``priority.apply_priority`` so that:
mute wins (removed outright), pin floats to front, deprioritize sinks to the back. Nothing
self-tunes — a project's disposition changes only when the human sets it.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Dict, List, Optional

_FILE = Path(__file__).resolve().parents[2] / "var" / "project_disposition.json"
_LOCK = threading.RLock()


def _norm(ids) -> List[str]:
    out: List[str] = []
    seen: set[str] = set()
    for x in ids or []:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def get_disposition() -> Dict[str, List[str]]:
    """The saved disposition ``{"muted": [...], "deprioritized": [...]}`` (empty if unset)."""
    with _LOCK:
        try:
            data = json.loads(_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    return {"muted": _norm(data.get("muted")),
            "deprioritized": _norm(data.get("deprioritized"))}


def set_disposition(muted=None, deprioritized=None) -> Dict[str, List[str]]:
    """Persist both tiers. An id in both lists is treated as muted (mute wins)."""
    mut = _norm(muted)
    mset = set(mut)
    dep = [d for d in _norm(deprioritized) if d not in mset]
    payload = {"muted": mut, "deprioritized": dep}
    with _LOCK:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def apply_disposition(order: List[str],
                      disposition: Optional[Dict[str, List[str]]] = None) -> List[str]:
    """Drop muted ids from `order` and move deprioritized ids to the back.

    Pure — the orchestrator passes its risk order in and gets a dispositioned order out.
    Relative order is otherwise preserved; ids absent from `order` are ignored.
    """
    disp = disposition if disposition is not None else get_disposition()
    muted = set(disp.get("muted", []))
    deprioritized = set(disp.get("deprioritized", []))
    kept = [p for p in order if p not in muted]
    front = [p for p in kept if p not in deprioritized]
    back = [p for p in kept if p in deprioritized]
    return front + back
