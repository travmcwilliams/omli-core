"""Autorun run mode — *how* the GO runner picks work (the human's operating gear).

A single human-set mode, stored in a small mutable JSON file (``var/run_mode.json``) like
the throttle dial and priority chain: UI state that changes, not an append-only artifact.
Nothing self-tunes — the orchestrator (and the floor's GO button) read this to decide what
a GO does. Five gears:

- **all**   — sweep every project risk-first, non-stop (the original GO behavior; default).
- **focus** — work only the single top-priority project this pass, ignore the rest.
- **plan**  — a planning pass: create the top project's plan if it has none, else advance it,
              enqueuing the next concrete steps into the Up-Next pool (no execution).
- **next**  — run only the next Up-Next task, then stop (the surgical gear). Executed by the
              floor's interactive handoff, not the headless orchestrator.
- **sleep** — idle. OMLi rests and does nothing until the human switches gears. Respects the
              "no always-on daemon" primitive — sleep is a resting state, not a timer loop.

Unknown/invalid values fall back to ``all``.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List

_FILE = Path(__file__).resolve().parents[2] / "var" / "run_mode.json"
_LOCK = threading.RLock()

DEFAULT = "all"

# id -> display metadata for the floor's mode selector (kept here so the UI has one source).
MODES: Dict[str, Dict[str, str]] = {
    "all":   {"icon": "▦", "label": "All",     "desc": "Sweep every project risk-first, non-stop"},
    "focus": {"icon": "◎", "label": "Focus",   "desc": "Work only the top-priority project"},
    "plan":  {"icon": "🗺", "label": "Plan",    "desc": "Create or advance the top project's plan"},
    "next":  {"icon": "▸", "label": "Next-up", "desc": "Run the next Up-Next task, then stop"},
    "sleep": {"icon": "☾", "label": "Sleep",   "desc": "Idle — OMLi rests until you switch gears"},
}


def get_run_mode() -> str:
    """The saved run mode, or the default (``all``) if unset/invalid."""
    with _LOCK:
        try:
            data = json.loads(_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return DEFAULT
    m = data.get("mode") if isinstance(data, dict) else data
    m = str(m or "").strip().lower()
    return m if m in MODES else DEFAULT


def set_run_mode(mode) -> str:
    """Persist the run mode (one of :data:`MODES`); invalid falls back to ``all``."""
    m = str(mode or "").strip().lower()
    if m not in MODES:
        m = DEFAULT
    with _LOCK:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps({"mode": m}, indent=2), encoding="utf-8")
    return m


def mode_catalog() -> List[Dict[str, Any]]:
    """The ordered mode list (id + display metadata) for the floor's selector."""
    order = ["all", "focus", "plan", "next", "sleep"]
    return [{"id": k, **MODES[k]} for k in order]
