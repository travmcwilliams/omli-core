"""Lifecycle status — what the Mind reflects instead of a manual Run button.

OMLi is a passive, event-driven hub (Primitive 5: no daemon, no orchestrator). So the
Mind shouldn't be *driven* by a button — it should *reflect* a single operating state
derived from real, on-disk signals:

  working   -> incoming traffic now: pending bridge requests, or a project mid-beacon
  awaiting  -> a human gate is open: governance proposals waiting (rare)
  ready     -> nothing live, but there's a backlog (un-run inputs / open roadmap todos)
  dormant   -> nothing to do at all

Everything here is read-only and best-effort: a missing/empty queue file just means
"nothing pending", never an error.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from omli.artifacts import ArtifactStore
from omli.bridge.client import DEFAULT_REQUEST_STORE
from omli.viz.roadmap import load_roadmap
from omli.viz.topology import build_family_metrics

_ROOT = Path(__file__).resolve().parents[2]
_INGEST = _ROOT / "var" / "artifacts.jsonl"
_ACTIVITY = _ROOT / "var" / "activity.jsonl"
# Governance findings have no durable store yet (FindingStore is in-memory). We read a
# conventional path so the "awaiting" state lights up the day something writes proposals.
_FINDINGS = _ROOT / "var" / "findings.jsonl"

_ACTIVE_BEACON = {"start", "progress", "run", "running", "working"}
# The "…running…" badge used to lump these together, so a project with nothing but
# uncommitted git edits looked like it was executing a task. Split the signal:
#   executing -> a task is genuinely running (a pool item marked running, or a real
#                run/working beacon emitted by project code).
#   editing   -> the git watcher saw uncommitted changes ("progress"); nobody is
#                necessarily running anything.
_EXECUTING_BEACON = {"start", "run", "running", "working"}
_EDITING_BEACON = {"progress"}

# A beacon-derived "executing" signal is a one-shot marker (an autorun/dispatch emits a
# single `start`), not a heartbeat: when the run then happens interactively it leaves no
# terminal beacon, so the `start` status would otherwise pin the project as "executing"
# forever. So a beacon only counts as executing while it is *recent*; past this window
# the project is treated as idle. The authoritative pool-`running` signal is exempt (a
# task explicitly marked running is really running), and "editing" (uncommitted changes)
# is a durable state shown with its own age, so it is not TTL'd. Kept in intentional sync
# with omli/viz/activity_board.py (_BEACON_TTL there).
_BEACON_TTL = timedelta(minutes=15)
# A pool item marked `running` by an interactive dispatch never gets a completion signal
# (the run happens in the floor terminal), so a longer window ages a stuck one out of the
# executing view. An item with no `started_at` (legacy, pre-stamp) is treated as stale.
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


def _pending_requests() -> list[dict]:
    """Bridge requests that haven't reached an OutcomeRecord yet, newest first."""
    if not DEFAULT_REQUEST_STORE.exists():
        return []
    store = ArtifactStore.from_log(DEFAULT_REQUEST_STORE)
    out: list[dict] = []
    for ci in store.by_kind("CanonicalInput"):
        if store.is_terminal_done(ci.id):
            continue
        p = ci.payload
        frm, to, intent = p.get("from"), p.get("to"), p.get("intent")
        params = p.get("params") or {}
        tgt = params.get("target")
        summary = f"{frm or '?'} → {to or '?'} · {intent or 'request'}"
        if tgt:
            summary += f"  (target={tgt})"
        out.append({"id": ci.id, "from": frm, "to": to, "intent": intent,
                    "summary": summary, "when": getattr(ci, "created_at", None)})
    out.sort(key=lambda r: r.get("when") or "", reverse=True)
    return out


# var/activity.jsonl reached 75 MB / 308,623 lines on this host, and a single /api/status
# parsed all of it TWICE — once for _beacon_last and again for recent_runs — costing ~3.6s per
# request before any other work. Both consumers want a tiny digest of a large append-only log,
# so one pass now produces both and is cached until the file changes.
#
# The digest is cached, never the parsed records: 308k record dicts would cost hundreds of MB
# of resident memory, which is a worse problem than the one being fixed. What is retained is
# one beacon per project plus a bounded tail of finished runs — both small and bounded.
_RUNS_KEEP = 200
_digest_lock = threading.Lock()
_digest_cache: dict = {"key": None, "value": None}


def _activity_digest() -> tuple[dict[str, dict], list[dict]]:
    """One pass over the activity log -> (last beacon per project, newest finished runs).

    Cached on the log's (mtime, size). The file is append-only, so an unchanged stat means an
    unchanged digest. Single-flight for the same reason build_family_metrics is: this is on a
    polled endpoint, and concurrent cold callers would otherwise each parse the whole file.
    """
    try:
        st = _ACTIVITY.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}, []
    cached = _digest_cache
    if cached["key"] == key:
        return cached["value"]
    with _digest_lock:
        if _digest_cache["key"] == key:  # filled while we waited
            return _digest_cache["value"]
        last: dict[str, dict] = {}
        runs: list[dict] = []
        for rec in _read_jsonl(_ACTIVITY):
            pj = rec.get("project")
            if pj:
                last[pj] = rec
            if rec.get("status") in ("done", "error"):
                runs.append(rec)
        # Keep only the newest few hundred finished runs; callers ask for single digits.
        runs.sort(key=lambda r: r.get("ts") or "", reverse=True)
        value = (last, runs[:_RUNS_KEEP])
        _digest_cache["key"], _digest_cache["value"] = key, value
        return value


def _beacon_last() -> dict[str, dict]:
    """Each project's most-recent full activity-beacon record (oldest→newest wins)."""
    return _activity_digest()[0]


def _pool_running_projects(now: datetime | None = None) -> set[str]:
    """Projects with a pool item genuinely marked ``running`` (the only place a task is
    explicitly executing), excluding items whose dispatch has gone stale (see
    :data:`_RUNNING_TTL`). Best-effort: a missing/locked pool is just empty."""
    now = now or datetime.now(timezone.utc)
    try:
        from omli.viz import pool
        return {str(it["project"]) for it in pool.list_pool()
                if it.get("status") == "running" and it.get("project")
                and _recent(it.get("started_at") or "", now, _RUNNING_TTL)}
    except Exception:
        return set()


def _split_activity(*, now: datetime | None = None) -> tuple[list[str], list[str]]:
    """(executing, editing) — a task is running vs a project merely has uncommitted edits.

    A beacon only counts as *executing* while it is recent (see :data:`_BEACON_TTL`) so a
    stale one-shot dispatch beacon doesn't pin a project forever; the pool-`running`
    signal is always authoritative. ``now`` is injectable for deterministic tests.
    """
    now = now or datetime.now(timezone.utc)
    last = _beacon_last()
    executing = _pool_running_projects(now) | {
        pj for pj, rec in last.items()
        if str(rec.get("status") or "") in _EXECUTING_BEACON
        and _recent(rec.get("ts") or "", now)}
    editing = {pj for pj, rec in last.items()
               if str(rec.get("status") or "") in _EDITING_BEACON} - executing
    return sorted(executing), sorted(editing)


def _inflight_projects() -> list[str]:
    """Projects whose most recent activity beacon is still an in-progress status.

    Retained as the union (executing ∪ editing) so existing callers/tests keep working;
    new surfaces should prefer :func:`_split_activity` for the honest breakdown.
    """
    executing, editing = _split_activity()
    return sorted(set(executing) | set(editing))


def _ingested_projects() -> list[str]:
    if not _INGEST.exists():
        return []
    ist = ArtifactStore.from_log(_INGEST)
    seen: list[str] = []
    for a in ist.by_kind("CanonicalInput"):
        pj = a.payload.get("project")
        if pj and pj not in seen:
            seen.append(pj)
    return seen


def _open_todos() -> int:
    """Total un-done requirements across every project's roadmap."""
    total = 0
    for f in build_family_metrics():
        s = load_roadmap(f["id"], f.get("path"))["stats"]
        total += max(0, s["total"] - s["done"])
    return total


def _pending_approvals() -> int:
    return sum(1 for rec in _read_jsonl(_FINDINGS) if rec.get("status") == "proposed")


# --------------------------------------------------------------------------- #
# Completed real runs — for the plain-English summary card (no simulated pass).
# A "run" is a real thing that finished: a bridge request that reached an
# OutcomeRecord, or a project that announced a done/error beacon.
# --------------------------------------------------------------------------- #
def _narrate_bridge(payload: dict) -> tuple[str, str, bool]:
    to = payload.get("request_to") or "bridge"
    frm = payload.get("request_from") or "a caller"
    intent = payload.get("intent") or "request"
    target = payload.get("target")
    status = payload.get("status")
    ok = status == "success"
    title = f"{to} · {intent}"
    if ok:
        line = f"{to} finished an {intent} run for {frm}"
        if target:
            line += f" (target {target})"
        line += "."
        facts = []
        r2 = (payload.get("metrics") or {}).get("r2")
        if r2 is not None:
            try:
                facts.append(f"best model r² = {float(r2):.3f}")
            except (TypeError, ValueError):
                pass
        stages = payload.get("completed_stages")
        if isinstance(stages, list) and stages:
            facts.append(f"{len(stages)} stages completed")
        body = line + (("\n" + " · ".join(facts) + ".") if facts else "") + "\nStatus: success."
    else:
        reason = payload.get("reason") or status or "unknown"
        body = (f"{to}'s {intent} run for {frm} did not complete.\n"
                f"Status: {status} — {reason}.")
    return title, body, ok


def _narrate_beacon(rec: dict) -> tuple[str, str, bool]:
    project = rec.get("project") or "a project"
    action = rec.get("action") or "activity"
    detail = rec.get("detail") or ""
    ok = rec.get("status") == "done"
    title = f"{project} · {action}"
    verb = "finished" if ok else "hit an error on"
    body = f"{project} {verb} {action}" + (f": {detail}" if detail else "") + "."
    if not ok:
        body += " Status: error."
    return title, body, ok


def recent_runs(limit: int = 8) -> list[dict]:
    """Completed real runs (bridge OutcomeRecords + done/error beacons), newest first."""
    runs: list[dict] = []

    if DEFAULT_REQUEST_STORE.exists():
        store = ArtifactStore.from_log(DEFAULT_REQUEST_STORE)
        for a in store.by_kind("OutcomeRecord"):
            title, body, ok = _narrate_bridge(a.payload)
            runs.append({
                "id": a.id, "when": getattr(a, "created_at", None) or "",
                "source": "bridge", "project": a.payload.get("request_to"),
                "ok": ok, "title": title, "narrative": body,
            })

    for rec in _activity_digest()[1]:
        title, body, ok = _narrate_beacon(rec)
        ts = rec.get("ts") or ""
        runs.append({
            "id": f"beacon:{rec.get('project')}:{rec.get('action')}:{ts}",
            "when": ts, "source": "beacon", "project": rec.get("project"),
            "ok": ok, "title": title, "narrative": body,
        })

    runs.sort(key=lambda r: r.get("when") or "", reverse=True)
    return runs[:limit]


def build_status() -> dict:
    """Compute the Mind's single operating state from real queue/beacon/backlog signals."""
    reqs = _pending_requests()
    executing, editing = _split_activity()
    inflight = sorted(set(executing) | set(editing))
    ingested = _ingested_projects()
    open_todos = _open_todos()
    approvals = _pending_approvals()

    backlog = len(ingested) + open_todos
    active = bool(reqs) or bool(inflight)

    if approvals > 0:
        state, label = "awaiting", "Awaiting approval"
        reason = f"{approvals} governance proposal{'s' if approvals != 1 else ''} awaiting a human"
    elif active:
        state, label = "working", "Working"
        bits = []
        if reqs:
            bits.append(f"{len(reqs)} incoming request{'s' if len(reqs) != 1 else ''}")
        if executing:
            bits.append(f"{len(executing)} executing")
        if editing:
            bits.append(f"{len(editing)} editing")
        reason = " · ".join(bits)
    elif backlog > 0:
        state, label = "ready", "On · ready"
        reason = (f"{len(ingested)} project{'s' if len(ingested) != 1 else ''} + "
                  f"{open_todos} open todo{'s' if open_todos != 1 else ''} queued")
    else:
        state, label = "dormant", "Dormant"
        reason = "nothing queued"

    # nodes that should grow + pulsate: requesters, served targets, and live projects
    incoming = sorted({
        *(r["from"] for r in reqs if r.get("from")),
        *(r["to"] for r in reqs if r.get("to")),
        *inflight,
    })

    runs = recent_runs(limit=1)
    last_run = runs[0] if runs else None

    return {
        "state": state,
        "label": label,
        "reason": reason,
        "counts": {
            "pending_requests": len(reqs), "inflight": len(inflight),
            "executing": len(executing), "editing": len(editing),
            "ingested": len(ingested), "open_todos": open_todos,
            "backlog": backlog, "approvals": approvals,
        },
        "requests": reqs,
        "inflight_projects": inflight,
        "executing_projects": executing,
        "editing_projects": editing,
        "incoming": incoming,
        "last_run": last_run,
    }
