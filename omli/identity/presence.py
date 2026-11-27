"""Live presence — who is on a surface right now, in memory only.

Presence is deliberately NOT persisted: it is ephemeral signal, not workflow state,
so writing it to the append-only logs would be a category error (primitive 4/5).
The registry is a single-process dict with TTL-based lazy eviction — no background
task, no database. "How long" (`active_ms`) accrues only while a peer reports it is
actively editing AND its heartbeats are close together, so idle time and dropped
connections never inflate it.

Single-worker assumption: like the SSE buses in the server, this lives in one
process. Running multiple uvicorn workers would split presence across them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Optional

TTL_S = 15.0


@dataclass
class Presence:
    uid: str
    name: str
    surface: str
    cursor: Optional[dict]
    selection: Optional[str]
    editing: bool
    last_beat: float
    active_ms: float

    def as_dict(self, now: float) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "name": self.name,
            "cursor": self.cursor,
            "selection": self.selection,
            "editing": self.editing,
            "active_ms": round(self.active_ms),
            "idle_s": round(now - self.last_beat, 1),
        }


class PresenceRegistry:
    """In-memory roster keyed by (uid, surface), evicted lazily after TTL_S."""

    def __init__(self, ttl_s: float = TTL_S) -> None:
        self._ttl = ttl_s
        self._by_key: dict[tuple[str, str], Presence] = {}

    def heartbeat(self, uid: str, name: str, surface: str, *,
                  cursor: Optional[dict] = None, selection: Optional[str] = None,
                  editing: bool = False, now: Optional[float] = None) -> list[dict]:
        now = time.monotonic() if now is None else now
        key = (uid, surface)
        p = self._by_key.get(key)
        if p is None:
            p = Presence(uid, name, surface, cursor, selection, editing, now, 0.0)
            self._by_key[key] = p
        else:
            # The elapsed gap is time spent in the PREVIOUSLY reported state, so
            # attribute it to p.editing (not the new flag). Gaps beyond the TTL mean
            # the peer was gone (closed tab), so they never count as active.
            gap = now - p.last_beat
            if p.editing and 0 < gap < self._ttl:
                p.active_ms += gap * 1000.0
            p.name, p.cursor, p.selection, p.editing, p.last_beat = (
                name, cursor, selection, editing, now)
        return self.roster(surface, now=now)

    def roster(self, surface: str, *, now: Optional[float] = None) -> list[dict]:
        now = time.monotonic() if now is None else now
        out: list[dict] = []
        dead: list[tuple[str, str]] = []
        for key, p in self._by_key.items():
            if now - p.last_beat > self._ttl:
                dead.append(key)
            elif p.surface == surface:
                out.append(p.as_dict(now))
        for key in dead:
            self._by_key.pop(key, None)
        out.sort(key=lambda d: d["name"].lower())
        return out

    def latest_for(self, uid: str, *, now: Optional[float] = None) -> Optional[dict]:
        """The freshest non-expired surface a user is on — their 'current screen'.

        Used to ground the assistant in what the caller is actually looking at (surface +
        selection) without threading that state through every client request. Returns
        ``{surface, selection, editing, idle_s}`` for the most recently beaten surface, or
        ``None`` if the user has no live presence.
        """
        now = time.monotonic() if now is None else now
        best: Optional[Presence] = None
        for (puid, _surface), p in self._by_key.items():
            if puid != uid or now - p.last_beat > self._ttl:
                continue
            if best is None or p.last_beat > best.last_beat:
                best = p
        if best is None:
            return None
        return {"surface": best.surface, "selection": best.selection,
                "editing": best.editing, "idle_s": round(now - best.last_beat, 1)}

    def leave(self, uid: str, surface: str) -> None:
        self._by_key.pop((uid, surface), None)
