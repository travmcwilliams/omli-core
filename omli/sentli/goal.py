"""Stable active_goal_id for the ops stream (SENTLI S2).

One goal keeps one id across every step; a new goal gets a different id.
The context is process-local (no store write). Beacon reads it; it never raises.
"""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

_lock = threading.Lock()
_current: Optional[str] = None


def make_goal_id(goal: str) -> str:
    digest = hashlib.sha256(goal.encode("utf-8")).hexdigest()[:16]
    return f"goal-{digest}"


def current_goal_id() -> Optional[str]:
    with _lock:
        return _current


def set_goal_id(goal_id: Optional[str]) -> None:
    with _lock:
        global _current
        _current = goal_id


@contextmanager
def goal_scope(goal: str) -> Iterator[str]:
    gid = make_goal_id(goal)
    prev = current_goal_id()
    set_goal_id(gid)
    try:
        yield gid
    finally:
        set_goal_id(prev)
