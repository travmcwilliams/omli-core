"""Autorun throttle — how many projects the "GO" runner works at once.

A single human-set concurrency dial (the resource ceiling), stored in a small mutable JSON
file (``var/autorun_throttle.json``) like the priority chain and Up-Next pool: UI state that
changes, not an append-only artifact. Nothing self-tunes — the orchestrator reads this to size
its worker pool, so raising the dial is the *only* way OMLi ever uses more resources. Default 1
(exactly today's one-at-a-time behavior), clamped to 1..8 so the ceiling stays bounded.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

_FILE = Path(__file__).resolve().parents[2] / "var" / "autorun_throttle.json"
_LOCK = threading.RLock()

DEFAULT = 1
MIN = 1
MAX = 8


def _clamp(n: int) -> int:
    return max(MIN, min(MAX, n))


def get_throttle() -> int:
    """The saved worker count (1..8), or the default (1) if unset/invalid."""
    with _LOCK:
        try:
            data = json.loads(_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return DEFAULT
    n = data.get("workers") if isinstance(data, dict) else data
    if n is None:
        return DEFAULT
    try:
        return _clamp(int(n))
    except (TypeError, ValueError):
        return DEFAULT


def set_throttle(n) -> int:
    """Persist the worker count, clamped to 1..8. Returns what was written."""
    try:
        val = _clamp(int(n))
    except (TypeError, ValueError):
        val = DEFAULT
    with _LOCK:
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps({"workers": val}, indent=2), encoding="utf-8")
    return val
