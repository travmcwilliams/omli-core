"""Live-Ops board — the expanded, honest view behind the Mind's "Working" badge.

The Control Room badge compresses everything into one line ("N projects running…").
This module builds the drill-down the ``/activity`` page renders: two truthful lanes
(a task genuinely *executing* vs a project merely *being edited*), a row of metrics
tiles read straight off the ``var/*.jsonl`` ledgers, and a per-project 24h activity
sparkline. It is a pure read-only observer — it reads on-disk ledgers and the pool, and
never drives a run or mutates anything (Primitive 5: passive hub, no orchestrator).

Every source is best-effort: a missing/empty ledger just means "nothing here", never an
error. The durable trail is ``var/activity.jsonl`` (beacons), ``var/up_next.json`` (the
pool — the only place a task is explicitly ``running``) and ``var/token_usage.jsonl``.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from omli.viz.usage import build_usage

# A beacon-derived "executing" signal is a one-shot dispatch marker, not a heartbeat, so it
# only counts while recent — past this window the stale beacon no longer pins a project to
# the executing lane. Pool-`running` (authoritative) and the editing lane are exempt. Kept
# in intentional sync with omli/viz/status.py (_BEACON_TTL there).
_BEACON_TTL = timedelta(minutes=15)
# A pool item marked `running` by an interactive dispatch gets no completion signal, so a
# longer window ages a stuck one out of the executing lane; no `started_at` (legacy) is
# treated as stale. Kept in intentional sync with omli/viz/status.py (_RUNNING_TTL there).
_RUNNING_TTL = timedelta(hours=2)


def _recent(ts: str, now: datetime, ttl: timedelta = _BEACON_TTL) -> bool:
    """True if a timestamp is within ``ttl`` of ``now`` (blank/unparseable = stale)."""
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t) <= ttl

_ROOT = Path(__file__).resolve().parents[2]
_ACTIVITY = _ROOT / "var" / "activity.jsonl"

# Beacon statuses that mean a task is truly running vs a git-edit ("progress") signal.
# Kept in sync with omli/viz/status.py by intent — both split the same activity stream.
_EXECUTING_BEACON = {"start", "run", "running", "working"}
_EDITING_BEACON = {"progress"}

_SPARK_HOURS = 24  # width of the per-project activity sparkline, one bucket per hour


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    return out


def _last_per_project(activity: list[dict]) -> dict[str, dict]:
    """Each project's most-recent full beacon record (file is oldest→newest)."""
    last: dict[str, dict] = {}
    for rec in activity:
        pj = rec.get("project")
        if pj:
            last[pj] = rec
    return last


def _pool_by_status(status: str) -> list[dict]:
    """Pool items in a given lifecycle status (best-effort; [] if the pool is unreadable)."""
    try:
        from omli.viz import pool
        return [it for it in pool.list_pool() if it.get("status") == status]
    except Exception:
        return []


def _pool_card(it: dict, *, fallback_title: str) -> dict:
    """Shape a pooled item into a board card (shared by the executing + queued lanes)."""
    return {
        "project": str(it.get("project") or ""),
        "title": it.get("title") or fallback_title,
        "why": it.get("why") or "", "ref": it.get("ref"),
        "tag": it.get("tag") or "", "id": it.get("id"),
        "source": "pool", "ts": it.get("added_at") or "",
    }


def build_board(*, now: datetime | None = None) -> dict:
    """Assemble the Live-Ops board. ``now`` is injectable for deterministic tests."""
    now = now or datetime.now(timezone.utc)
    activity = _read_jsonl(_ACTIVITY)
    last = _last_per_project(activity)

    # ---- executing lane: pool-running tasks, then real run/working beacons ----------
    executing: list[dict] = []
    seen: set[str] = set()
    for it in _pool_by_status("running"):
        if not _recent(it.get("started_at") or "", now, _RUNNING_TTL):
            continue  # stuck dispatch (or legacy, no started_at) — no longer executing
        card = _pool_card(it, fallback_title="(running task)")
        executing.append(card)
        if card["project"]:
            seen.add(card["project"])

    # ---- queued lane: pool items still waiting (managed from the board's add form) ---
    queued = [_pool_card(it, fallback_title="(queued task)")
              for it in _pool_by_status("queued")]

    # ---- editing lane + beacon-driven executing (a project not already in the pool) --
    editing: list[dict] = []
    for pj, rec in last.items():
        st = str(rec.get("status") or "")
        if st in _EXECUTING_BEACON and pj not in seen and _recent(rec.get("ts") or "", now):
            executing.append({
                "project": pj, "title": rec.get("action") or "running",
                "why": rec.get("detail") or "", "ref": None, "tag": "beacon",
                "id": None, "source": "beacon", "ts": rec.get("ts") or "",
            })
            seen.add(pj)
        elif st in _EDITING_BEACON:
            editing.append({
                "project": pj, "action": rec.get("action") or "editing",
                "detail": rec.get("detail") or "", "ts": rec.get("ts") or "",
                "actor": rec.get("actor") or "",
            })
    editing.sort(key=lambda e: e.get("ts") or "", reverse=True)

    # ---- metrics tiles: tokens (usage ledger) + done/error runs in the last 24h ------
    usage = build_usage()
    tokens_today = usage["daily"][-1]["total"] if usage.get("daily") else 0
    cutoff = (now - timedelta(hours=_SPARK_HOURS)).isoformat()
    done_24h = err_24h = 0
    for rec in activity:
        st, ts = rec.get("status"), rec.get("ts") or ""
        if ts < cutoff:
            continue
        if st == "done":
            done_24h += 1
        elif st == "error":
            err_24h += 1

    metrics = {
        "executing": len(executing),
        "queued": len(queued),
        "editing": len(editing),
        "projects_active": len(last),
        "tokens_today": tokens_today,
        "tokens_total": usage["totals"]["total"],
        "est_cost": usage["totals"]["est_cost"],
        "done_24h": done_24h,
        "error_24h": err_24h,
    }

    # ---- per-project rows with a 24h hourly sparkline (bucket 0 = oldest hour) --------
    sparks: dict[str, list[int]] = {}
    for rec in activity:
        pj, ts = rec.get("project"), rec.get("ts") or ""
        if not pj:
            continue
        arr = sparks.setdefault(pj, [0] * _SPARK_HOURS)
        try:
            hrs = (now - datetime.fromisoformat(ts)).total_seconds() / 3600.0
        except ValueError:
            continue
        if 0 <= hrs < _SPARK_HOURS:
            arr[_SPARK_HOURS - 1 - int(hrs)] += 1

    exec_names = {e["project"] for e in executing}
    projects: list[dict] = []
    for pj, rec in last.items():
        st = str(rec.get("status") or "")
        state = ("executing" if pj in exec_names
                 else "editing" if st in _EDITING_BEACON
                 else st or "idle")
        projects.append({
            "project": pj, "state": state,
            "action": rec.get("action") or "", "detail": rec.get("detail") or "",
            "last_ts": rec.get("ts") or "",
            "spark": sparks.get(pj, [0] * _SPARK_HOURS),
        })
    projects.sort(key=lambda p: p.get("last_ts") or "", reverse=True)

    return {
        "executing": executing,
        "queued": queued,
        "editing": editing,
        "metrics": metrics,
        "projects": projects,
        "spark_hours": _SPARK_HOURS,
        "generated_at": now.isoformat(),
    }
