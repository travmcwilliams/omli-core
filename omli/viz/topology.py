"""Build a live topology of platforms, agents, data sources, and information flow.

Domain-free (Primitive 1): the platform/service names and the data tables to probe come
from packs/topology.yaml (data). Everything else is derived from real OMLi state — the
bridge request store (who asked whom, and the outcome) and the ingest store (what's been
ingested). A best-effort SQLite probe reports which data sources are populated vs empty.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from omli.artifacts import ArtifactStore
from omli.bridge.client import DEFAULT_REQUEST_STORE

_OMLI_ROOT = Path(__file__).resolve().parents[2]
_TOPOLOGY_CFG = _OMLI_ROOT / "packs" / "topology.yaml"
_INGEST_STORE = _OMLI_ROOT / "var" / "artifacts.jsonl"


def _load_cfg() -> dict:
    if _TOPOLOGY_CFG.exists():
        return yaml.safe_load(_TOPOLOGY_CFG.read_text(encoding="utf-8")) or {}
    return {}


def absorb_map() -> dict[str, str]:
    """member project id -> the canonical platform that absorbed it (pack data).

    A project the hub scans is normally one card. But the artifact chain keys a
    project by whatever name the producing agent stamped on ``payload.project``, and
    one real thing can end up stamped several ways — several desired states for one
    customer, a chain whose input file was later merged away and deleted, a name
    written with an underscore where the registry uses a hyphen. The chain is
    append-only (P4), so those ids can never be corrected in place; folding them at
    READ time is the only honest way to show one thing as one thing.

    ``absorbs:`` on a platform entry in packs/topology.yaml names the members. Every
    project name lives there, never here (P1). A member that also has its own
    platform entry is ignored, because a card that names itself is not a duplicate.
    """
    platforms: dict = _load_cfg().get("platforms", {}) or {}
    out: dict[str, str] = {}
    for canonical, cfg in platforms.items():
        for member in ((cfg or {}).get("absorbs") or []):
            member = str(member)
            if member and member != canonical and member not in platforms:
                out[member] = canonical
    return out


def _probe_sources(platform_cfg: dict) -> list[dict]:
    db = platform_cfg.get("db")
    sources = platform_cfg.get("sources", []) or []
    if not db or not Path(db).exists():
        return [{"label": s["label"], "rows": None, "status": "unknown"} for s in sources]
    out = []
    con = sqlite3.connect(db)
    try:
        for s in sources:
            try:
                n = con.execute('select count(*) from "%s"' % s["table"]).fetchone()[0]
            except Exception:
                n = None
            out.append({
                "label": s["label"], "rows": n,
                "status": "unknown" if n is None else ("ok" if n > 0 else "empty"),
            })
    finally:
        con.close()
    return out


# --------------------------------------------------------------------------- #
# Per-project metrics: on-disk size + 30-day usage (drives node size/distance).
# Cached for the process lifetime — a full directory walk is expensive.
# --------------------------------------------------------------------------- #
_FAM_CACHE: list[dict] | None = None
_FAM_CACHE_T: float | None = None
# The walk is the most expensive read on the Mind, so it is both cached and single-flight
# (see build_family_metrics). A TTL rather than a process-lifetime cache: project sizes do
# drift, and a server that has been up for days should not report last week's disk.
_FAM_TTL_S = 900.0
_FAM_LOCK = threading.Lock()
#: Where the last walk is persisted, so a restart does not re-pay it on the first page load.
_FAM_STATE = _OMLI_ROOT / "var" / "family_metrics.json"
# Agent-tool scratch belongs here with .git and .venv, and its absence was not cosmetic:
# `.claude/worktrees/` held 441,933 files of leftover away-run checkouts on this host, which
# alone made a cold walk take 31s and pushed /api/status past its timeout. Those worktrees
# are duplicate checkouts of the very repo being measured, so counting them also double-counts
# the project's size. Prune the whole directory, not just the worktrees, on the same reasoning
# that prunes .venv: it is tooling state, not the project.
_SKIP_DIRS = {".git", ".claude", "node_modules", "__pycache__", ".venv", "venv",
              ".pytest_cache", ".mypy_cache", ".idea", ".ruff_cache"}


def _walk_metrics(path: str, cutoff: float) -> tuple[int, int]:
    """Return (total_bytes, files_modified_within_cutoff), pruning tooling dirs."""
    total = 0
    recent = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            total += st.st_size
            if st.st_mtime >= cutoff:
                recent += 1
    return total, recent


def _git_commits_30d(path: str) -> int | None:
    if not os.path.isdir(os.path.join(path, ".git")):
        return None
    try:
        r = subprocess.run(
            ["git", "-C", path, "log", "--since=30.days", "--oneline"],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            return None
        return sum(1 for ln in r.stdout.splitlines() if ln.strip())
    except Exception:
        return None


def _dirty_count(path: str) -> int:
    """Number of uncommitted changes (staged + unstaged + untracked), 0 if clean/non-git."""
    if not os.path.isdir(os.path.join(path, ".git")):
        return 0
    try:
        r = subprocess.run(
            ["git", "-C", path, "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15,
        )
        if r.returncode != 0:
            return 0
        return sum(1 for ln in r.stdout.splitlines() if ln.strip())
    except Exception:
        return 0


def build_family_metrics(refresh: bool = False) -> list[dict]:
    """Per ingested project: on-disk size (GB) + a 30-day 'frequency of use' signal.

    Cached, SINGLE-FLIGHT, and stale-while-revalidate. Each property fixes a measured fault:

    * single-flight — the cache was a bare global with no lock, so every request arriving
      while it was cold started its own full walk of all 35 project trees. The floor polls
      this through /api/status, so polls stampeded each other and latency GREW under load
      (25s then 57s, measured back-to-back on this host).
    * stale-while-revalidate — the walk costs ~34s and is dominated by data-heavy projects
      (one large project's document corpus alone took 22s). Blocking a polled endpoint on that
      once per TTL just moves the stall rather than removing it, so an expired cache is
      served immediately and refreshed on a background thread.

    Only a genuinely empty cache blocks, and ``refresh=True`` still forces a synchronous
    rebuild so callers that need current numbers can demand them.
    """
    if refresh:
        with _FAM_LOCK:
            return _build_family_metrics_uncached()
    if _FAM_CACHE is None:
        _load_fam_cache()  # a prior process may have left one on disk
    if _FAM_CACHE is None:
        with _FAM_LOCK:
            if _FAM_CACHE is not None:  # filled while we waited
                return _FAM_CACHE
            return _build_family_metrics_uncached()
    if not _fam_fresh():
        _kick_fam_refresh()
    return _FAM_CACHE


def _kick_fam_refresh() -> None:
    """Rebuild the cache on a background thread, at most one at a time."""
    if not _FAM_LOCK.acquire(blocking=False):
        return  # a refresh is already running; the stale value is good enough meanwhile

    def _run() -> None:
        try:
            _build_family_metrics_uncached()
        except Exception:  # noqa: BLE001 - a failed refresh must not kill the server thread
            global _FAM_CACHE_T
            _FAM_CACHE_T = time.monotonic()  # back off rather than spin on a broken walk
        finally:
            _FAM_LOCK.release()

    threading.Thread(target=_run, name="fam-metrics-refresh", daemon=True).start()


def _fam_fresh() -> bool:
    """True when the cached walk exists and is still inside its TTL."""
    return (_FAM_CACHE is not None and _FAM_CACHE_T is not None
            and (time.monotonic() - _FAM_CACHE_T) < _FAM_TTL_S)


def _load_fam_cache() -> None:
    """Seed the in-memory cache from the last process's walk, if one was persisted.

    A restart would otherwise re-pay the full ~34s walk on the first page load, which is the
    stall this whole path exists to remove. The persisted value is always loaded as STALE, so
    a background refresh is scheduled immediately and the numbers self-correct within one
    cycle — the cache is a latency device, never a source of truth.
    """
    global _FAM_CACHE, _FAM_CACHE_T
    try:
        raw = json.loads(_FAM_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    rows = raw.get("families") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        return
    _FAM_CACHE = rows
    _FAM_CACHE_T = time.monotonic() - _FAM_TTL_S  # deliberately expired -> refresh on use


def _save_fam_cache(rows: list[dict]) -> None:
    try:
        _FAM_STATE.parent.mkdir(parents=True, exist_ok=True)
        _FAM_STATE.write_text(json.dumps({"families": rows}, indent=2), encoding="utf-8")
    except OSError:
        pass  # a cache that cannot be persisted is a slow start, not an error


def _build_family_metrics_uncached() -> list[dict]:
    """The walk itself. Callers must hold ``_FAM_LOCK``."""
    global _FAM_CACHE, _FAM_CACHE_T
    cutoff = time.time() - 30 * 86400
    absorbed = absorb_map()
    rows: dict[str, dict] = {}
    if _INGEST_STORE.exists():
        ist = ArtifactStore.from_log(_INGEST_STORE)
        seen: set[str] = set()
        for a in ist.by_kind("CanonicalInput"):
            proj = a.payload.get("project")
            path = a.payload.get("path")
            if not proj or proj in seen:
                continue
            seen.add(proj)
            exists = bool(path) and os.path.isdir(path)
            size_bytes, recent = (0, 0)
            git_uses = None
            if exists:
                size_bytes, recent = _walk_metrics(path, cutoff)
                git_uses = _git_commits_30d(path)
            uses = git_uses if git_uses is not None else recent
            row = {
                "id": proj, "path": path, "exists": exists,
                "size_gb": round(size_bytes / 1e9, 3),
                "uses": uses,
                "uses_source": "git commits" if git_uses is not None else "files modified",
            }
            # An absorbed member contributes its disk and its activity to the card
            # that absorbed it, instead of orbiting as a second planet of the same
            # thing. Each raw project is still walked exactly once, so the fold costs
            # nothing on the slowest read the Mind makes.
            cid = absorbed.get(proj, proj)
            prior = rows.get(cid)
            if prior is None:
                row["id"] = cid
                rows[cid] = row
            else:
                prior["size_gb"] = round(prior["size_gb"] + row["size_gb"], 3)
                prior["uses"] = (prior["uses"] or 0) + (row["uses"] or 0)
                if row["exists"] and not prior["exists"]:
                    prior["path"] = row["path"]
                    prior["exists"] = True
                    prior["uses_source"] = row["uses_source"]
    out = list(rows.values())
    _FAM_CACHE = out
    _FAM_CACHE_T = time.monotonic()
    _save_fam_cache(out)
    return out


# /api/commits is polled by the floor, but each probe spawns ~2 git subprocesses per
# registered project (~750ms median measured over 3 days of runtime logs — the slowest
# endpoint on the Mind by 7x). Same discipline as hardware._gpu(): bursts of polls share
# one probe; git state doesn't change meaningfully inside the TTL.
_COMMITS_TTL_S = 30.0
_commits_cache: dict = {"t": None, "key": None, "value": None}


def recent_commits(limit: int = 40, per_project: int = 6) -> dict:
    """Recent git commits across all registered projects + the OMLi hub.

    Returns {commits:[{project,hash,subject,when,author}],
             projects:[{id,last_commit,dirty}]} sorted newest-first. Cached for
    ``_COMMITS_TTL_S``; ``_recent_commits_probe`` is the uncached read.
    """
    now = time.monotonic()
    key = (limit, per_project)
    if _commits_cache["t"] is not None and _commits_cache["key"] == key \
            and (now - _commits_cache["t"]) < _COMMITS_TTL_S:
        return _commits_cache["value"]
    result = _recent_commits_probe(limit=limit, per_project=per_project)
    _commits_cache["t"], _commits_cache["key"] = now, key
    _commits_cache["value"] = result
    return result


def _recent_commits_probe(limit: int = 40, per_project: int = 6) -> dict:
    """Uncached read: git log + dirty count subprocesses across every project."""
    targets: list[tuple[str, str]] = [
        (f["id"], f["path"]) for f in build_family_metrics()
        if f.get("exists") and f.get("path")
    ]
    targets.append(("omli", str(_OMLI_ROOT)))  # the hub itself

    commits: list[dict] = []
    projects: list[dict] = []
    seen: set[str] = set()
    fmt = "%h%x1f%s%x1f%cI%x1f%an"
    for pid, path in targets:
        if pid in seen:
            continue
        seen.add(pid)
        if not os.path.isdir(os.path.join(path, ".git")):
            continue
        try:
            r = subprocess.run(
                ["git", "-C", path, "log", f"-n{per_project}", f"--pretty=format:{fmt}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15,
            )
            if r.returncode != 0:
                continue
        except Exception:
            continue
        last = None
        for ln in r.stdout.splitlines():
            parts = ln.split("\x1f")
            if len(parts) < 4:
                continue
            short, subj, iso, author = parts[0], parts[1], parts[2], parts[3]
            commits.append({"project": pid, "hash": short, "subject": subj,
                            "when": iso, "author": author})
            if last is None:
                last = iso
        if last:
            projects.append({"id": pid, "last_commit": last,
                             "dirty": _dirty_count(path)})

    commits.sort(key=lambda e: e["when"], reverse=True)
    projects.sort(key=lambda p: p["last_commit"] or "", reverse=True)
    return {"commits": commits[:limit], "projects": projects}


def build_topology() -> dict[str, Any]:
    cfg = _load_cfg()
    platforms_cfg: dict = cfg.get("platforms", {}) or {}

    flows: list[dict] = []
    agents: set[str] = set()
    seen_platforms: set[str] = set()
    stats = {"requests": 0, "success": 0, "error": 0}

    if DEFAULT_REQUEST_STORE.exists():
        store = ArtifactStore.from_log(DEFAULT_REQUEST_STORE)
        for a in store.all():
            agents.add(a.provenance.agent)
            if a.kind == "OutcomeRecord":
                p = a.payload
                stats["requests"] += 1
                st = p.get("status")
                if st == "success":
                    stats["success"] += 1
                elif st == "error":
                    stats["error"] += 1
                if p.get("request_from"):
                    seen_platforms.add(p["request_from"])
                if p.get("request_to"):
                    seen_platforms.add(p["request_to"])
                flows.append({
                    "from": p.get("request_from"), "to": p.get("request_to"),
                    "intent": p.get("intent"), "status": st,
                    "target": p.get("target"),
                    "r2": (p.get("metrics") or {}).get("r2"),
                    "when": a.created_at,
                })

    ingested: list[str] = []
    if _INGEST_STORE.exists():
        absorbed = absorb_map()
        ist = ArtifactStore.from_log(_INGEST_STORE)
        for a in ist.by_kind("CanonicalInput"):
            # Only genuine project-ingestion inputs carry a "project". Bridge
            # request chains (from/to/intent) can land in this store too — skip
            # them so the Mind doesn't render hash-id "folder" nodes.
            proj = a.payload.get("project")
            if proj:
                # The floor calls ensureFamily() on each of these, so an absorbed
                # member has to be folded HERE too — otherwise the old node is
                # created before /api/families ever reports the merged one.
                ingested.append(absorbed.get(proj, proj))

    names = list(dict.fromkeys(list(platforms_cfg.keys()) + sorted(seen_platforms) + ["omli"]))
    platforms = []
    for name in names:
        pc = platforms_cfg.get(name, {})
        node = {
            "id": name,
            "label": pc.get("label", name),
            "icon": pc.get("icon", "📦"),
            "role": pc.get("role", "requester"),
        }
        if pc.get("db") is not None or pc.get("sources"):
            node["sources"] = _probe_sources(pc)
        # per-platform last outcome status (for the node badge)
        outs = [f for f in flows if name in (f["from"], f["to"])]
        if outs:
            node["last_status"] = outs[-1]["status"]
            node["runs"] = len(outs)
        platforms.append(node)

    # last r2 for a quick headline
    last_r2 = next((f["r2"] for f in reversed(flows) if f.get("r2") is not None), None)

    return {
        "platforms": platforms,
        "agents": sorted(agents),
        "flows": flows,
        "ingested": ingested,
        "stats": stats,
        "last_r2": last_r2,
    }
