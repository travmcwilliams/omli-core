"""The Mind's Up-Next pool — a persisted, priority-ordered queue of task cards.

Scrum cards on the project page get *added* here (not dragged). Each pooled item
is scored by ``omli.viz.triage`` (severity / time-sensitivity / risk) and the pool
is served sorted by that composite, so the Mind works the most consequential items
first. The runner (``omli.viz.runner``) executes them one at a time.

State lives in a single JSON file (``var/up_next.json``) rather than the append-only
logs used elsewhere, because pool items are *mutable* (their status changes as they
run). All access goes through a process lock so the async server and the runner
thread never race on the file.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Optional

from omli.viz.triage import score

_ROOT = Path(__file__).resolve().parents[2]
_POOL_FILE = _ROOT / "var" / "up_next.json"
_LOCK = threading.RLock()

# Status lifecycle for a pooled item.
STATUSES = ("queued", "running", "done", "failed")


def _load() -> list[dict[str, Any]]:
    if not _POOL_FILE.exists():
        return []
    try:
        data = json.loads(_POOL_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (ValueError, OSError):
        return []


def _save(items: list[dict[str, Any]]) -> None:
    _POOL_FILE.parent.mkdir(parents=True, exist_ok=True)
    _POOL_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def _uid(items: list[dict[str, Any]]) -> str:
    n = 1 + max((int(str(i.get("id", "u0"))[1:] or 0) for i in items), default=0)
    return f"u{n}"


def add(card: dict[str, Any], *, added_at: str = "") -> dict[str, Any]:
    """Add a suggestion card to the pool (scored + queued). Returns the pooled item."""
    with _LOCK:
        items = _load()
        item = {
            "id": _uid(items),
            "project": str(card.get("project", "") or ""),
            "title": str(card.get("title", "") or "(untitled)"),
            "why": str(card.get("why", "") or ""),
            "ref": card.get("ref"),
            "tag": str(card.get("tag", "") or ""),
            "priority": card.get("priority"),
            "scores": score(card),
            "status": "queued",
            "added_at": added_at,
        }
        items.append(item)
        _save(items)
        return item


def list_pool() -> list[dict[str, Any]]:
    """All pooled items, sorted for the Mind's Up-Next queue.

    Order: running first, then queued, then failed, then done. Within the queued
    group, items a human has hand-prioritised (``manual_rank`` set, via
    :func:`reorder`) float to the top in that exact order; anything not manually
    ranked falls below them, still sorted risk-first by triage total.
    """
    with _LOCK:
        items = _load()
    order = {"running": 0, "queued": 1, "failed": 2, "done": 3}

    def _key(i: dict[str, Any]) -> tuple[int, int, int, int]:
        mr = i.get("manual_rank")
        rank = mr if isinstance(mr, int) else -1
        status = i.get("status")
        status_key = order.get(status, 1) if isinstance(status, str) else 1
        total = int((i.get("scores") or {}).get("total", 0))
        return (status_key, 0 if rank >= 0 else 1, max(rank, 0), -total)

    items.sort(key=_key)
    return items


def reorder(ordered_ids: list[str]) -> list[dict[str, Any]]:
    """Hand-prioritise the queue: assign ``manual_rank`` by position in
    ``ordered_ids`` (index 0 = worked first). Ids not present are left unranked
    and fall back to risk-first ordering. Returns the freshly sorted pool.
    """
    with _LOCK:
        items = _load()
        rank_of = {iid: idx for idx, iid in enumerate(ordered_ids)}
        for i in items:
            iid = i.get("id")
            if iid in rank_of:
                i["manual_rank"] = rank_of[iid]
        _save(items)
    return list_pool()


def get(item_id: str) -> Optional[dict[str, Any]]:
    with _LOCK:
        for i in _load():
            if i.get("id") == item_id:
                return i
    return None


def set_status(item_id: str, status: str, *, at: str = "") -> Optional[dict[str, Any]]:
    """Update an item's status; returns the updated item (or None if absent).

    Transitioning to ``running`` stamps ``started_at`` (the dispatch time). Because an
    interactive dispatch leaves no completion signal, readers use that timestamp to age a
    long-stuck ``running`` item out of the "executing" view instead of pinning it forever.
    """
    if status not in STATUSES:
        raise ValueError(f"bad status {status!r}")
    with _LOCK:
        items = _load()
        found = None
        for i in items:
            if i.get("id") == item_id:
                i["status"] = status
                if status == "running":
                    from datetime import datetime, timezone
                    i["started_at"] = at or datetime.now(timezone.utc).isoformat()
                found = i
                break
        if found is not None:
            _save(items)
        return found


def remove(item_id: str) -> bool:
    with _LOCK:
        items = _load()
        kept = [i for i in items if i.get("id") != item_id]
        if len(kept) == len(items):
            return False
        _save(kept)
        return True


def next_queued() -> Optional[dict[str, Any]]:
    """The highest-priority item still queued (what 'Run' starts next)."""
    queued = [i for i in list_pool() if i.get("status") == "queued"]
    return queued[0] if queued else None


# Queue pause: a soft flag the UI respects so the pool doesn't auto-advance to the
# next task. (A *running* task is stopped by cancelling its stream, not by this.)
_PAUSED = {"on": False}


def set_paused(on: bool) -> bool:
    _PAUSED["on"] = bool(on)
    return _PAUSED["on"]


def is_paused() -> bool:
    return _PAUSED["on"]
