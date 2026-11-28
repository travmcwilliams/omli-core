"""Live processes — view + guarded control of OS processes and OMLi's running work.

Three panes of one question: "what is running right now, and can I stop it?"

  * **Local** — every OS process on the box (task-manager style), with OMLi's own
    processes tagged by architectural role (reusing ``omli.viz.perf``'s attribution).
    Control = terminate, behind a deterministic deny-list: never this server, never
    its ancestors, never Windows-critical system processes. Every kill is appended to
    the activity log (append-only, Primitive 4) so the action is auditable.
  * **OMLi work** — the hub's running work aggregated from its real signals: the
    autorun orchestrator, the Up-Next pool, live beacons, and bridge requests that
    haven't reached an OutcomeRecord. All read-side state is *derived* — nothing here
    adds a workflowState (Primitive 3). Bridge tool runs and PTY terminals are child
    processes of this server, so they appear (and are killable) in the Local pane.
  * **Cloud** — remote targets come from the Connection Registry, the only place a
    concrete external target is named. Until one is registered this pane is an honest
    stub, not a simulation.

Everything is best-effort and human-click-driven: no LLM anywhere, and nothing here
retries or remediates on its own. Failed control actions land as error beacons and are
triaged AFTER the fact by the deterministic resolver (``omli/resolve``) — verification-
only auto-resolution, every outcome acknowledged by a human via the attention queue.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import psutil

_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- #
# kill guard — deterministic, fail-closed
# --------------------------------------------------------------------------- #
# Windows-critical processes: killing these crashes or destabilises the OS session.
# Name match is case-insensitive on the base image name.
CRITICAL_NAMES = frozenset({
    "system", "system idle process", "registry",
    "memory compression", "memcompression", "secure system", "securesystem",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "fontdrvhost.exe",
    "dwm.exe", "sihost.exe", "explorer.exe",
})


def protected_pids() -> frozenset[int]:
    """This server's pid + every ancestor — killing any of them kills the Mind."""
    import os
    pids = {os.getpid()}
    try:
        p: Optional[psutil.Process] = psutil.Process(os.getpid())
        while p is not None:
            pids.add(p.pid)
            p = p.parent()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return frozenset(pids)


def deny_reason(pid: int, name: str, protected: frozenset[int]) -> Optional[str]:
    """Why a kill is refused, or None if it may proceed. Pure — unit-testable."""
    if pid <= 4:
        return "system pseudo-process"
    if pid in protected:
        return "this OMLi server (or an ancestor of it)"
    if (name or "").strip().lower() in CRITICAL_NAMES:
        return f"critical system process ({name})"
    return None


def kill_process(pid: int, *, force: bool = False) -> dict[str, Any]:
    """Terminate one process behind the deny-list. Returns {ok, pid, name, error?}.

    ``force`` escalates terminate() to kill() (SIGKILL / TerminateProcess). The
    guard runs against the *live* process name so a recycled pid can't slip past.
    """
    try:
        proc = psutil.Process(int(pid))
        name = proc.name()
    except psutil.NoSuchProcess:
        return {"ok": False, "pid": pid, "name": None, "error": "no such process"}
    except psutil.AccessDenied:
        return {"ok": False, "pid": pid, "name": None, "error": "access denied"}

    reason = deny_reason(proc.pid, name, protected_pids())
    if reason:
        return {"ok": False, "pid": pid, "name": name, "error": f"refused: {reason}"}

    try:
        if force:
            proc.kill()
        else:
            proc.terminate()
        gone, _alive = psutil.wait_procs([proc], timeout=3)
        exited = bool(gone)
    except psutil.NoSuchProcess:
        exited = True
    except psutil.AccessDenied:
        return {"ok": False, "pid": pid, "name": name, "error": "access denied"}
    return {"ok": True, "pid": pid, "name": name, "exited": exited,
            "forced": bool(force)}


def audit(action: str, detail: str, *, status: str = "done", actor: str = "") -> dict:
    """Append one control-action fact to the activity log (append-only, never raises)."""
    from omli.beacon import ACTIVITY_LOG
    rec = {"project": "omli", "action": action, "status": status, "detail": detail,
           "ts": datetime.now(timezone.utc).isoformat()}
    if actor:
        rec["actor"] = actor
    try:
        ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True)
        with ACTIVITY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass
    return rec


# --------------------------------------------------------------------------- #
# local pane — the process table
# --------------------------------------------------------------------------- #
def list_processes(*, query: str = "", omli_only: bool = False,
                   limit: int = 0) -> dict[str, Any]:
    """All OS processes, cpu-sorted, with OMLi role tags and kill-guard flags.

    psutil's ``process_iter`` caches ``Process`` instances between calls, so the
    ``cpu_percent`` attr is a delta since the previous poll — the page's steady
    polling supplies the comparison window (first poll reads 0, same as the HUD).
    """
    from omli.viz.perf import _iter_roleful
    role_of: dict[int, str] = {}
    try:
        for role, proc, _name in _iter_roleful():
            role_of[proc.pid] = role
    except Exception:
        pass

    protected = protected_pids()
    q = (query or "").strip().lower()
    rows: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["name", "status", "create_time",
                                     "cpu_percent", "memory_info"]):
        info = proc.info
        name = info.get("name") or ""
        pid = proc.pid
        role = role_of.get(pid)
        if omli_only and role is None:
            continue
        if q and q not in name.lower() and q != str(pid):
            continue
        mem = info.get("memory_info")
        started = info.get("create_time")
        try:
            started_iso = (datetime.fromtimestamp(started, tz=timezone.utc).isoformat()
                           if started else None)
        except (OverflowError, OSError, ValueError):
            started_iso = None
        rows.append({
            "pid": pid,
            "name": name,
            "role": role,
            "status": info.get("status"),
            "cpu_pct": round(info.get("cpu_percent") or 0.0, 1),
            "rss_mb": round((mem.rss if mem else 0) / 1e6, 1),
            "started": started_iso,
            "protected": deny_reason(pid, name, protected) is not None,
        })
    rows.sort(key=lambda r: (r["cpu_pct"], r["rss_mb"]), reverse=True)
    if limit and limit > 0:
        rows = rows[:limit]
    return {"procs": rows, "total": len(rows),
            "sampled_at": datetime.now(timezone.utc).isoformat()}


# --------------------------------------------------------------------------- #
# OMLi pane — running work, derived from the real signals
# --------------------------------------------------------------------------- #
def _cloud_targets() -> dict[str, Any]:
    """Remote targets from the Connection Registry — empty until one is registered."""
    reg_path = _ROOT / "packs" / "connection_registry.yaml"
    if not reg_path.exists():
        return {"registered": 0, "targets": [],
                "note": "no connection registry — remote/cloud work will appear here "
                        "once a target is registered (packs/connection_registry.yaml)"}
    try:
        from omli.connections.schema import load_registry
        reg = load_registry(reg_path)
        targets = [{"id": c.connection_id} for c in reg.connections]
        return {"registered": len(targets), "targets": targets,
                "registry_version": reg.metadata.registry_version,
                "status": reg.metadata.status}
    except Exception as exc:
        return {"registered": 0, "targets": [], "note": f"registry unreadable: {exc}"}


def work_snapshot() -> dict[str, Any]:
    """One aggregate answer to "what is OMLi running right now?" — all derived, all
    best-effort (a missing signal is just empty, never an error)."""
    from omli.viz import orchestrator, pool
    from omli.viz.status import _pending_requests, _split_activity

    try:
        orch = orchestrator.status()
    except Exception:
        orch = {}
    try:
        items = pool.list_pool()
        paused = pool.is_paused()
    except Exception:
        items, paused = [], False
    try:
        executing, editing = _split_activity()
    except Exception:
        executing, editing = [], []
    try:
        requests = _pending_requests()
    except Exception:
        requests = []

    return {
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "orchestrator": orch,
        "pool": {"items": items, "paused": paused},
        "executing": executing,
        "editing": editing,
        "requests": requests,
        "cloud": _cloud_targets(),
    }
