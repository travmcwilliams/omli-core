"""Autorun orchestrator — the "GO" button.

A convenience runner (viz layer, not the core choreography): on GO it syncs hub context to
every registered project, orders the projects by RISK (blocked work, open items, low
completion), then works each one's backlog chain through the real gated Agent pipeline —
non-stop, one after another, streaming to the Mind — until every project is done or the
user hits STOP. Honors $OMLI_PORT via the forwarder, so it animates whichever Mind is up.

Runs in a daemon thread; a single shared state dict is polled by the GUI. This is the one
place OMLi takes initiative, so it is deliberately bounded: one pass over all projects per
GO, a hard stop flag checked between projects, and no auto-restart.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]

_STATE: dict[str, Any] = {
    "running": False, "stop": False, "phase": "idle",
    "total": 0, "done": 0, "current": None, "order": [], "results": [], "message": "",
    "workers": 1, "mode": "all",
}
_LOCK = threading.Lock()


def status() -> dict[str, Any]:
    return dict(_STATE)


def stop() -> dict[str, Any]:
    _STATE["stop"] = True
    _STATE["message"] = "stopping after the current project…"
    return dict(_STATE)


def start() -> dict[str, Any]:
    with _LOCK:
        if _STATE["running"]:
            return dict(_STATE)
        _STATE.update(running=True, stop=False, phase="starting", total=0, done=0,
                      current=None, order=[], results=[], message="", workers=1, mode="all")
    threading.Thread(target=_run, daemon=True).start()
    return dict(_STATE)


# --------------------------------------------------------------------------- #
def _sync_all() -> int:
    """Sync hub context into every active project. Best-effort; returns how many synced."""
    n = 0
    try:
        from omli.context.sync import active_entries, sync_entry
        for e in active_entries():
            try:
                sync_entry(e)
                n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n


def _risk_order() -> list[str]:
    """Ingested projects ranked by risk/importance (most blocked + open + least done first)."""
    from omli.viz.roadmap import load_roadmap
    from omli.viz.topology import build_family_metrics
    scored: list[tuple[float, str]] = []
    for f in build_family_metrics():
        s = load_roadmap(f["id"], f.get("path"))["stats"]
        risk = (s.get("blocked", 0) * 3 + s.get("doing", 0) * 1.5 + s.get("todo", 0)
                + (100 - s.get("pct", 0)) / 20.0)
        scored.append((risk, f["id"]))
    scored.sort(reverse=True)
    return [pid for _, pid in scored]


def _plan_pass(order: list[str]) -> tuple[list[str], int]:
    """Plan mode: create-or-advance the top project's plan by enqueuing its next concrete
    steps into the Up-Next pool. ``build_suggestions`` already handles both cases — with no
    roadmap it yields an "Author a roadmap" step (create); with one it yields advance steps.
    Enqueues up to 3 fresh steps for the top project, skipping ones already pooled. Returns
    (planned_projects, steps_enqueued). No execution — the human runs the queued steps.
    """
    target = order[:1]  # the focused project — the same top the other gears lead with
    if not target:
        return [], 0
    from omli.viz import pool
    from omli.viz.project import build_project_profile
    existing = {(i.get("project"), str(i.get("title", "")).lower()) for i in pool.list_pool()}
    enq = 0
    for pid in target:
        try:
            prof = build_project_profile(pid, refresh=True)
        except Exception:
            prof = None
        if not prof:
            continue
        for s in (prof.get("suggestions") or [])[:3]:
            key = (pid, str(s.get("title", "")).lower())
            if key in existing:
                continue
            try:
                pool.add({"project": pid, "title": s.get("title"), "why": s.get("why"),
                          "ref": s.get("ref"), "tag": s.get("tag") or "plan",
                          "priority": s.get("priority")})
                existing.add(key)
                enq += 1
            except Exception:
                pass
    return target, enq


def _packs() -> dict:
    from omli.packs.loader import load_pack
    pd = _ROOT / "packs" / "backlog"
    files = {"Spec": "spec.yaml", "DecisionRecord": "decision.yaml",
             "WorkResult": "work.yaml", "OutcomeRecord": "outcome.yaml"}
    return {k: load_pack(pd / v) for k, v in files.items()}


def _run() -> None:
    from omli.backlog.processor import DEFAULT_STORE, process_backlog
    from omli.beacon import beat
    from omli.events.bus import EventBus
    from omli.models.provider import default_provider_table
    from omli.models.registry import load_registry
    from omli.viz.forward import MindForwarder
    try:
        from omli.viz.disposition import apply_disposition, get_disposition
        from omli.viz.priority import apply_priority, get_priority
        from omli.viz.runmode import get_run_mode
        from omli.viz.throttle import get_throttle
        mode = get_run_mode()
        _STATE["mode"] = mode

        # Idle gears short-circuit before any sync/scan — nothing to do, so do nothing.
        # --- Sleep: a resting gear — do nothing this GO (no daemon, no timer loop). ------
        if mode == "sleep":
            _STATE.update(order=[], total=0, phase="sleeping",
                          message="sleep mode — OMLi is idle · switch gears to wake")
            return
        # --- Next-up: the interactive floor handles the handoff, not this headless runner. -
        if mode == "next":
            _STATE.update(order=[], total=0, phase="done",
                          message="next-up mode — use ‘▶ run next’ to hand off the top task")
            return

        _STATE["phase"] = "syncing"
        _STATE["message"] = "syncing hub context to all projects…"
        synced = _sync_all()

        pinned = get_priority()
        disp = get_disposition()
        # mute drops projects, deprioritize sinks them, pin floats to front (pin wins over sink).
        order = apply_priority(apply_disposition(_risk_order(), disp), pinned)

        # --- Focus: work only the single top-priority project. --------------------------
        if mode == "focus":
            order = order[:1]
        # --- Plan: a planning pass — create/advance the top project's plan, enqueue steps. -
        if mode == "plan":
            planned, n = _plan_pass(order)
            _STATE.update(order=planned, total=len(planned), phase="done",
                          message=(f"plan mode — enqueued {n} step{'s' if n != 1 else ''} for "
                                   f"{planned[0]}" if planned else "plan mode — nothing to plan"))
            return

        workers = get_throttle()
        _STATE["order"] = order
        _STATE["total"] = len(order)
        _STATE["workers"] = workers
        _STATE["phase"] = "working"
        muted_n = len(disp.get("muted", []))
        bits = [f"{mode} · synced {synced} projects"]
        if pinned:
            bits.append(f"{len(pinned)} prioritised first")
        if muted_n:
            bits.append(f"{muted_n} muted")
        bits.append(f"{workers} worker{'s' if workers != 1 else ''}")
        _STATE["message"] = " · ".join(bits)

        registry = load_registry(_ROOT / "packs" / "backlog" / "registry.yaml")
        packs = _packs()
        providers = default_provider_table()
        store = str(_ROOT / DEFAULT_STORE)

        def _work_one(pid: str) -> None:
            # Honor the hard-stop between projects: a project not yet started is skipped.
            if _STATE["stop"]:
                return
            with _LOCK:
                _STATE["current"] = pid
            beat(pid, action="autorun", status="start", detail="GO")
            # Each worker gets its OWN bus + forwarder so concurrent Mind streams
            # (throttle > 1) don't clobber one another's context.
            fwd = MindForwarder()
            bus = EventBus()
            bus.subscribe(fwd)
            try:
                res = process_backlog(
                    store, registry, packs, providers, bus=bus, projects=[pid],
                    force=True,
                    on_project_start=lambda p, ci: fwd.set_context(
                        project=p, requester="omli", trace=ci.id),
                )
                r = res[0] if res else {"project": pid, "status": "no-op"}
                beat(pid, action="autorun", status="done",
                     detail=(r.get("assessment") or r.get("status") or "")[:80])
            except Exception as exc:
                r = {"project": pid, "status": "error", "error": str(exc)[:120]}
                beat(pid, action="autorun", status="error", detail=str(exc)[:80])
            with _LOCK:
                _STATE["results"].append(r)
                _STATE["done"] += 1

        if workers <= 1:
            # Exactly today's behavior: one project at a time, hard-stop between.
            for pid in order:
                if _STATE["stop"]:
                    break
                _work_one(pid)
        else:
            # Bounded worker pool — still one pass, no auto-restart. The dial is the
            # only resource lever and it's human-set; nothing self-tunes.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(_work_one, order))

        _STATE["phase"] = "stopped" if _STATE["stop"] else "done"
        _STATE["message"] = ("stopped by user" if _STATE["stop"]
                             else f"all {_STATE['done']} projects processed")
    except Exception as exc:
        _STATE["phase"] = "error"
        _STATE["message"] = str(exc)[:160]
    finally:
        _STATE["running"] = False
        _STATE["current"] = None
        _STATE["stop"] = False
