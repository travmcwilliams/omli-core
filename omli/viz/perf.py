"""Performance aggregator — OMLi's resource + throughput telemetry, by architecture.

The floor HUD's ``hardware`` feed answers "how loaded is the *box*". This module answers
the two questions that one can't:

  * **Which part of OMLi is using the CPU/GPU?** — Layer 2 attributes host load to the
    actual OS processes and maps each to an architectural role (``inference`` = the model
    runtime / Ollama, which owns essentially all GPU; ``serving`` = this uvicorn process;
    ``orchestration`` = watchers/spawned tooling).
  * **What is each subsystem *doing*?** — Layer 3 reads the in-process ``metrics`` registry
    (fed by the EventBus tap + the serving middleware) and groups the counters/timers by
    subsystem: the artifact chain, gates, the model tier, the bridge, and the serving layer.

Everything is best-effort and read-only. psutil per-process CPU% is a delta since the last
sample, so — exactly like ``hardware.cpu_percent`` — we keep primed ``Process`` handles and
let the HUD's polling supply the comparison window. Nothing here raises: a missing probe
just omits its field so the panel degrades gracefully on any machine.
"""

from __future__ import annotations

import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

import psutil

from omli import metrics
from omli.viz import hardware

_SELF_PID = os.getpid()

# ~15 minutes of compact history at the HUD's ~1s poll cadence, bounded so it can't grow.
_MAX_HISTORY = 900
_HISTORY: deque[dict[str, Any]] = deque(maxlen=_MAX_HISTORY)
_HISTORY_LOCK = threading.RLock()

# Cache of primed Process handles so per-process cpu_percent() reports load since the
# previous sample rather than a meaningless 0. Keyed by pid; pruned as processes exit.
_LOCK = threading.RLock()
_PROCS: dict[int, psutil.Process] = {}


# --------------------------------------------------------------------------- #
# Layer 2 — per-process attribution → architectural role
# --------------------------------------------------------------------------- #
def _iter_roleful() -> list[tuple[str, psutil.Process, str]]:
    """(role, process, display_name) for every process that maps to an OMLi role.

    Deliberately cheap: fetching a process cmdline on Windows opens the process and, over
    the hundreds of processes on a box, costs seconds — so we never pull cmdline for the
    whole table. Instead we resolve the roles we care about directly:

      * ``serving``       — this uvicorn process (by pid).
      * ``orchestration`` — this process's own children (watchers, spawned git/tools).
      * ``inference``     — processes whose *name* contains "ollama" (name is cheap).

    A single cmdline read only happens for the tiny set of python-named processes that are
    neither us nor our children, to catch a separately-launched OMLi worker.
    """
    out: list[tuple[str, psutil.Process, str]] = []
    seen: set[int] = set()

    # serving: this process.
    try:
        self_proc = psutil.Process(_SELF_PID)
        out.append(("serving", self_proc, self_proc.name()))
        seen.add(_SELF_PID)
        # orchestration: our own descendants (git, node, spawned tooling).
        for child in self_proc.children(recursive=True):
            if child.pid not in seen:
                try:
                    out.append(("orchestration", child, child.name()))
                    seen.add(child.pid)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass

    # inference + stray OMLi workers: one cheap pass over names only.
    for proc in psutil.process_iter(["name"]):
        pid = proc.pid
        if pid in seen:
            continue
        name = (proc.info.get("name") or "")
        low = name.lower()
        if "ollama" in low:
            out.append(("inference", proc, name))
            seen.add(pid)
        elif low.startswith("python") or low.startswith("pythonw"):
            # Only here do we pay for a cmdline read — and only for python processes.
            try:
                cl = " ".join(proc.cmdline()).lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if "omli.viz" in cl:
                out.append(("serving", proc, name))
                seen.add(pid)
            elif "omli" in cl:
                out.append(("orchestration", proc, name))
                seen.add(pid)
    return out


def _primed(proc: psutil.Process) -> psutil.Process:
    """Return a cached, cpu%-primed handle for this pid (priming on first sight)."""
    with _LOCK:
        cached = _PROCS.get(proc.pid)
        if cached is None:
            try:
                proc.cpu_percent(interval=None)  # prime; first call is always 0.0
            except Exception:
                pass
            _PROCS[proc.pid] = proc
            return proc
        return cached


def processes(gpu: Optional[dict] = None) -> dict[str, Any]:
    """Host load attributed to OMLi's processes, grouped by architectural role.

    GPU is attributed to the ``inference`` role: on a single-GPU workstation the card's
    load is the model runtime's, so we hang the host GPU sample there rather than shelling
    ``nvidia-smi`` a second time for per-pid compute-apps. ``gpu`` may be passed in from an
    already-taken host sample to avoid re-probing.
    """
    roles: dict[str, dict[str, Any]] = {}
    live_pids: set[int] = set()
    for role, raw, name in _iter_roleful():
        proc = _primed(raw)
        live_pids.add(proc.pid)
        try:
            cpu = proc.cpu_percent(interval=None)
            rss = proc.memory_info().rss / 1e6
            threads = proc.num_threads()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        bucket = roles.setdefault(
            role, {"cpu_pct": 0.0, "rss_mb": 0.0, "threads": 0, "count": 0, "procs": []}
        )
        bucket["cpu_pct"] += cpu
        bucket["rss_mb"] += rss
        bucket["threads"] += threads
        bucket["count"] += 1
        bucket["procs"].append(
            {"pid": proc.pid, "name": name, "cpu_pct": round(cpu, 1), "rss_mb": round(rss, 1)}
        )

    # prune handles for processes that have exited so the cache can't grow unbounded
    with _LOCK:
        for dead in [p for p in _PROCS if p not in live_pids]:
            _PROCS.pop(dead, None)

    for bucket in roles.values():
        bucket["cpu_pct"] = round(bucket["cpu_pct"], 1)
        bucket["rss_mb"] = round(bucket["rss_mb"], 1)
        bucket["procs"].sort(key=lambda p: p["cpu_pct"], reverse=True)

    # attribute the GPU to inference (the model runtime). Reuse a passed-in sample when
    # available; otherwise probe (cached upstream, so this is cheap on bursty polls).
    if gpu is None:
        try:
            gpu = hardware.read_hardware().get("gpu")
        except Exception:
            gpu = None
    if gpu is not None:
        roles.setdefault(
            "inference", {"cpu_pct": 0.0, "rss_mb": 0.0, "threads": 0, "count": 0, "procs": []}
        )["gpu"] = gpu

    return {
        "roles": roles,
        "total_cpu_pct": round(sum(b["cpu_pct"] for b in roles.values()), 1),
        "total_rss_mb": round(sum(b["rss_mb"] for b in roles.values()), 1),
    }


# --------------------------------------------------------------------------- #
# Layer 3 — in-process subsystem counters, grouped by architecture
# --------------------------------------------------------------------------- #
# Ordered longest-prefix-first so "http.error" beats "http". Each entry maps a metric-name
# prefix to the architectural subsystem it belongs to.
_SUBSYSTEM_OF: tuple[tuple[str, str], ...] = (
    ("artifact.", "Artifact chain"),
    ("gate.", "Gates & integrity"),
    ("model.", "Model & inference"),
    ("bridge.", "Bridge & orchestration"),
    ("http.", "Serving & viz"),
    ("sse.", "Serving & viz"),
    ("event.", "Events"),
)

# Fixed display order + descriptions so the HUD always renders the same architectural map,
# even before a subsystem has emitted its first metric.
SUBSYSTEMS: tuple[tuple[str, str], ...] = (
    ("Artifact chain", "Append-only artifact writes — the durable chain of record"),
    ("Gates & integrity", "Pre/post gate checks that sandwich every model call"),
    ("Model & inference", "Model calls, tokens, escalations, inference latency"),
    ("Bridge & orchestration", "Cross-project bridge requests and routing"),
    ("Serving & viz", "HTTP request throughput, latency, and live SSE streams"),
    ("Events", "Uncategorised choreography events on the bus"),
)


def _subsystem_for(name: str) -> str:
    for prefix, subsystem in _SUBSYSTEM_OF:
        if name.startswith(prefix):
            return subsystem
    return "Events"


def subsystems() -> dict[str, Any]:
    """Group the metrics registry's counters/timers by architectural subsystem."""
    snap = metrics.snapshot()
    groups: dict[str, dict[str, Any]] = {
        name: {"description": desc, "counters": {}, "timers": {}}
        for name, desc in SUBSYSTEMS
    }
    for name, value in snap["counters"].items():
        groups[_subsystem_for(name)]["counters"][name] = value
    for name, stats in snap["timers"].items():
        groups[_subsystem_for(name)]["timers"][name] = stats
    # gauges (e.g. sse.subscribers.*) attach to their subsystem too
    for name, value in snap["gauges"].items():
        groups[_subsystem_for(name)].setdefault("gauges", {})[name] = value
    return groups


# --------------------------------------------------------------------------- #
# assembled payload
# --------------------------------------------------------------------------- #
def snapshot() -> dict[str, Any]:
    """The full three-layer performance picture for the perf dashboard."""
    try:
        host = hardware.read_hardware()
    except Exception:
        host = {}
    return {
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "host": host,
        "processes": processes(gpu=host.get("gpu") if isinstance(host, dict) else None),
        "subsystems": subsystems(),
    }


def _compact(snap: dict[str, Any]) -> dict[str, Any]:
    """Flatten one snapshot to the scalar channels a time-series chart plots."""
    host = snap.get("host") or {}
    roles = (snap.get("processes") or {}).get("roles") or {}
    timers = metrics.snapshot()["timers"]

    def role_cpu(r: str) -> float:
        return round((roles.get(r) or {}).get("cpu_pct", 0.0), 1)

    return {
        "t": snap.get("sampled_at"),
        "host_cpu": (host.get("cpu") or {}).get("percent"),
        "host_mem": (host.get("mem") or {}).get("percent"),
        "host_gpu": (host.get("gpu") or {}).get("percent"),
        "serving_cpu": role_cpu("serving"),
        "inference_cpu": role_cpu("inference"),
        "http_p95": timers.get("http.latency", {}).get("p95", 0.0),
        "model_p95": timers.get("model.invoke_ms", {}).get("p95", 0.0),
    }


def sample_and_record() -> dict[str, Any]:
    """Take a fresh full snapshot, append its compact row to history, and return it."""
    snap = snapshot()
    with _HISTORY_LOCK:
        _HISTORY.append(_compact(snap))
    return snap


def history(limit: Optional[int] = None) -> list[dict[str, Any]]:
    """Recent compact rows, oldest→newest, for the perf charts."""
    with _HISTORY_LOCK:
        rows = list(_HISTORY)
    if limit is not None and limit >= 0:
        rows = rows[-limit:]
    return rows
