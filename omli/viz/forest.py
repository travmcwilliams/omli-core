"""Repo-forest view — a live working-tree of every scoped codebase.

Domain-free (Primitive 1): the list of projects is DATA, read from
``packs/projects.yaml`` via :func:`omli.roadmap.collect.registered_projects`.
Everything else is *derived* from real, on-disk state and never mutated:

* **git recency** — ``git log`` last-commit time per file, plus uncommitted
  working-tree changes (hottest of all).
* **OMLi context touches** — how often a project/file shows up in recent
  artifact-store entries (``var/artifacts.jsonl``).

A node's *hotness* blends the two, so a leaf "activates" (glows) when the code
it represents is recent or important to what OMLi is currently doing. This
module is read-only: it inspects git, parses ASTs, and reads the artifact log.
It writes nothing and calls no model.
"""

from __future__ import annotations

import ast
import math
import subprocess
import time
from pathlib import Path
from typing import Any

from omli.roadmap.collect import hub_root, registered_projects

# --- tuning knobs (not domain logic — display/perf bounds) -------------------
_HALF_LIFE_DAYS = 7.0          # git recency decays by half every N days
_RECENT_WINDOW_DAYS = 45       # only files touched within this window are "leaves"
_MAX_FILES_PER_PROJECT = 400   # keep the forest responsive on huge repos
_MAX_FUNCS_PER_FILE = 60
_MAX_TREE_FILES = 4000         # bound the per-project detail tree on huge repos
_ARTIFACT_TAIL = 4000          # scan the most recent N artifact lines for touches
_CACHE_TTL_S = 20.0            # live-poll hits this cache instead of rebuilding

_HUB = hub_root()
_ARTIFACTS = _HUB / "var" / "artifacts.jsonl"

# module-level cache: {signature: (built_at, forest)}
_CACHE: dict[str, tuple[float, dict]] = {}


def _run_git(root: Path, *args: str) -> str:
    """Best-effort ``git`` invocation rooted at *root*; '' on any failure."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=8,
        )
        return out.stdout if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - the forest must never crash the server
        return ""


def _is_git_repo(root: Path) -> bool:
    return _run_git(root, "rev-parse", "--is-inside-work-tree").strip() == "true"


def _git_recency(root: Path) -> tuple[dict[str, float], set[str]]:
    """Map each tracked file -> last-commit unix time, plus the set of dirty files.

    Dirty (uncommitted) files are the hottest signal, so callers treat them as
    "just now" regardless of the last commit time.
    """
    recency: dict[str, float] = {}
    cur = 0.0
    log = _run_git(
        root, "log", f"--since={_RECENT_WINDOW_DAYS} days ago",
        "--name-only", "--no-merges", "--pretty=format:@%ct",
    )
    for line in log.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("@"):
            try:
                cur = float(line[1:])
            except ValueError:
                cur = 0.0
        elif cur and line not in recency:
            recency[line] = cur  # first (most recent) commit wins

    dirty: set[str] = set()
    status = _run_git(root, "status", "--porcelain")
    for line in status.splitlines():
        rel = line[3:].strip().strip('"')
        if " -> " in rel:  # rename: take the destination
            rel = rel.split(" -> ", 1)[1]
        if rel:
            dirty.add(rel)
    return recency, dirty


def _extract_defs(path: Path) -> list[dict[str, Any]]:
    """Functions + methods in a Python file via AST. [] on unparseable files."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 - syntax errors, encodings, etc.
        return []
    defs: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs.append({"name": node.name, "kind": "function", "line": node.lineno})
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    defs.append({
                        "name": f"{node.name}.{sub.name}",
                        "kind": "method", "line": sub.lineno,
                    })
    return defs[:_MAX_FUNCS_PER_FILE]


def _context_touches() -> dict[str, int]:
    """Token -> mention count across the tail of the artifact log (lower-cased).

    Used as a cheap "importance to current OMLi context" signal. Never raises.
    """
    counts: dict[str, int] = {}
    if not _ARTIFACTS.exists():
        return counts
    try:
        lines = _ARTIFACTS.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return counts
    for line in lines[-_ARTIFACT_TAIL:]:
        low = line.lower()
        for tok in set(_tokens(low)):
            counts[tok] = counts.get(tok, 0) + 1
    return counts


def _tokens(text: str) -> list[str]:
    out, cur = [], []
    for ch in text:
        if ch.isalnum() or ch in "_-":
            cur.append(ch)
        elif cur:
            out.append("".join(cur)); cur = []
    if cur:
        out.append("".join(cur))
    return out


def _recency_score(ts: float, now: float) -> float:
    """0..1 exponential decay of a unix timestamp by _HALF_LIFE_DAYS."""
    if ts <= 0:
        return 0.0
    age_days = max(0.0, (now - ts) / 86400.0)
    return math.exp(-age_days * math.log(2) / _HALF_LIFE_DAYS)


def _project_tree(pid: str, root: Path, ctx: dict[str, int], now: float) -> dict[str, Any]:
    """Build one project's branch: dirs -> files -> functions/methods, with hotness."""
    exists = root.exists()
    node: dict[str, Any] = {
        "id": pid, "path": str(root), "exists": exists,
        "is_repo": False, "files": [], "hotness": 0.0,
    }
    if not exists:
        return node
    node["is_repo"] = _is_git_repo(root)
    recency, dirty = _git_recency(root) if node["is_repo"] else ({}, set())

    # candidate files: recently-touched tracked python files first, else a scan
    rels = [r for r in recency if r.endswith(".py")]
    rels += [r for r in dirty if r.endswith(".py") and r not in recency]
    if not node["is_repo"] or not rels:
        # Fall back to filesystem scan if not a repo OR if git returned no recent files
        rels = [str(p.relative_to(root).as_posix()) for p in root.rglob("*.py")]

    ctx_norm = max(ctx.values()) if ctx else 0
    pid_touch = ctx.get(pid.lower(), 0)
    files: list[dict[str, Any]] = []
    for rel in rels[:_MAX_FILES_PER_PROJECT]:
        fp = root / rel
        if not fp.is_file():
            continue
        is_dirty = rel in dirty
        git_rec = 1.0 if is_dirty else _recency_score(recency.get(rel, 0.0), now)
        stem = Path(rel).stem.lower()
        touch = ctx.get(stem, 0) + pid_touch
        ctx_score = (touch / ctx_norm) if ctx_norm else 0.0
        hotness = max(0.0, min(1.0, 0.6 * git_rec + 0.4 * ctx_score))
        files.append({
            "rel": rel,
            "dir": str(Path(rel).parent) if str(Path(rel).parent) != "." else "",
            "name": Path(rel).name,
            "dirty": is_dirty,
            "git_recency": round(git_rec, 3),
            "ctx": round(ctx_score, 3),
            "hotness": round(hotness, 3),
            "funcs": _extract_defs(fp),
        })
    files.sort(key=lambda f: f["hotness"], reverse=True)
    node["files"] = files
    node["hotness"] = round(max((f["hotness"] for f in files), default=0.0), 3)
    return node


def _project_root(pid: str) -> Path | None:
    """The on-disk root for a registered project id, or None if not registered."""
    for entry in registered_projects():
        if entry["id"] == pid:
            return Path(entry["path"])
    return None


def _tracked_rels(root: Path) -> list[str]:
    """Repo-relative posix paths of tracked files + untracked-not-ignored files.

    ``-z`` gives NUL-delimited, unquoted paths so unicode/spaces survive. The
    ``--others --exclude-standard`` pass adds brand-new files while still honoring
    ``.gitignore`` — so build artifacts / venvs stay out of the tree.
    """
    rels: list[str] = []
    seen: set[str] = set()
    for args in (("ls-files", "-z"), ("ls-files", "--others", "--exclude-standard", "-z")):
        for rel in _run_git(root, *args).split("\x00"):
            rel = rel.strip()
            if rel and rel not in seen:
                seen.add(rel)
                rels.append(rel)
    return rels


def _file_status(rel: str, recency: dict[str, float], dirty: set[str],
                 ctx: dict[str, int], ctx_norm: int, pid_touch: int,
                 now: float) -> dict[str, Any]:
    """Status leaf for one file: dirty flag, git recency, ctx blend, hotness."""
    is_dirty = rel in dirty
    git_rec = 1.0 if is_dirty else _recency_score(recency.get(rel, 0.0), now)
    stem = Path(rel).stem.lower()
    touch = ctx.get(stem, 0) + pid_touch
    ctx_score = (touch / ctx_norm) if ctx_norm else 0.0
    hotness = max(0.0, min(1.0, 0.6 * git_rec + 0.4 * ctx_score))
    last_ts = now if is_dirty else recency.get(rel, 0.0)
    return {
        "name": Path(rel).name,
        "rel": rel,
        "kind": "file",
        "dirty": is_dirty,
        "git_recency": round(git_rec, 3),
        "ctx": round(ctx_score, 3),
        "hotness": round(hotness, 3),
        "last_ts": last_ts,
    }


def _finalize_dir(name: str, path: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Turn the intermediate {_dirs,_files} map into a sorted node with rollups.

    A directory's status is the rollup of its subtree: total/dirty file counts,
    the hottest descendant, and the most-recent descendant timestamp — so a
    collapsed branch still advertises whether there's live work inside it.
    """
    dirs: list[dict[str, Any]] = []
    for dname in raw["_dirs"]:
        dpath = f"{path}/{dname}" if path else dname
        dirs.append(_finalize_dir(dname, dpath, raw["_dirs"][dname]))
    files = sorted(raw["_files"], key=lambda f: (-f["hotness"], f["name"].lower()))

    file_count = len(files) + sum(d["file_count"] for d in dirs)
    dirty_count = sum(1 for f in files if f["dirty"]) + sum(d["dirty_count"] for d in dirs)
    hotness = max([f["hotness"] for f in files] + [d["hotness"] for d in dirs] + [0.0])
    last_ts = max([f["last_ts"] for f in files] + [d["last_ts"] for d in dirs] + [0.0])
    # hottest subtrees first, then alphabetical; dirs sort above files in the UI
    dirs.sort(key=lambda d: (-d["hotness"], d["name"].lower()))
    return {
        "name": name,
        "path": path,
        "kind": "dir",
        "dirs": dirs,
        "files": files,
        "file_count": file_count,
        "dirty_count": dirty_count,
        "hotness": round(hotness, 3),
        "last_ts": last_ts,
    }


def build_project_tree(pid: str, *, use_cache: bool = True) -> dict[str, Any]:
    """One project's full directory tree (git-tracked + dirty), status per node.

    The drill-down behind a forest branch: dirs -> files, every node carrying the
    same dirty/recency/hotness status the forest uses, with directory rollups so a
    collapsed branch shows whether live work sits inside it. Read-only; never
    raises for a single bad repo; cached for _CACHE_TTL_S like the forest.
    """
    now = time.time()
    key = f"projtree::{pid}"
    if use_cache:
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < _CACHE_TTL_S:
            return hit[1]

    root = _project_root(pid)
    empty_root = _finalize_dir(pid, "", {"_dirs": {}, "_files": []})
    result: dict[str, Any] = {
        "id": pid,
        "path": str(root) if root else "",
        "exists": bool(root and root.exists()),
        "is_repo": False,
        "generated_at": now,
        "half_life_days": _HALF_LIFE_DAYS,
        "window_days": _RECENT_WINDOW_DAYS,
        "truncated": False,
        "root": empty_root,
        "totals": {"files": 0, "dirty": 0, "hot_files": 0},
    }
    if not result["exists"]:
        _CACHE[key] = (now, result)
        return result

    try:
        result["is_repo"] = _is_git_repo(root)
        recency, dirty = _git_recency(root) if result["is_repo"] else ({}, set())
        if result["is_repo"]:
            rels = _tracked_rels(root)
        else:
            rels = [str(p.relative_to(root).as_posix())
                    for p in root.rglob("*") if p.is_file()]
        result["truncated"] = len(rels) > _MAX_TREE_FILES
        rels = rels[:_MAX_TREE_FILES]

        ctx = _context_touches()
        ctx_norm = max(ctx.values()) if ctx else 0
        pid_touch = ctx.get(pid.lower(), 0)

        # nest each file into an intermediate {_dirs,_files} map, then finalize
        raw: dict[str, Any] = {"_dirs": {}, "_files": []}
        for rel in rels:
            parts = rel.split("/")
            node = raw
            for seg in parts[:-1]:
                node = node["_dirs"].setdefault(seg, {"_dirs": {}, "_files": []})
            node["_files"].append(
                _file_status(rel, recency, dirty, ctx, ctx_norm, pid_touch, now))

        root_node = _finalize_dir(pid, "", raw)
        result["root"] = root_node
        result["totals"] = {
            "files": root_node["file_count"],
            "dirty": root_node["dirty_count"],
            "hot_files": _count_hot(root_node),
        }
    except Exception:  # noqa: BLE001 - a bad repo never crashes the drill-down
        pass

    _CACHE[key] = (now, result)
    return result


def _count_hot(node: dict[str, Any], thresh: float = 0.3) -> int:
    """Files with hotness >= thresh anywhere in the subtree."""
    n = sum(1 for f in node["files"] if f["hotness"] >= thresh)
    return n + sum(_count_hot(d, thresh) for d in node["dirs"])


def build_forest(*, use_cache: bool = True) -> dict[str, Any]:
    """The whole forest: every registered project as a hotness-ranked branch.

    Merged view (OMLi hub + all scoped projects). Cached for _CACHE_TTL_S so a
    live-polling UI stays cheap. Read-only; never raises for a single bad repo.
    """
    now = time.time()
    if use_cache:
        hit = _CACHE.get("forest")
        if hit and (now - hit[0]) < _CACHE_TTL_S:
            return hit[1]

    ctx = _context_touches()
    projects = []
    for entry in registered_projects():
        try:
            projects.append(_project_tree(entry["id"], Path(entry["path"]), ctx, now))
        except Exception:  # noqa: BLE001 - one bad repo never sinks the forest
            projects.append({
                "id": entry["id"], "path": entry["path"], "exists": False,
                "is_repo": False, "files": [], "hotness": 0.0,
            })
    projects.sort(key=lambda p: (p["exists"], p["hotness"]), reverse=True)

    forest = {
        "generated_at": now,
        "half_life_days": _HALF_LIFE_DAYS,
        "window_days": _RECENT_WINDOW_DAYS,
        "projects": projects,
        "totals": {
            "projects": len(projects),
            "present": sum(1 for p in projects if p["exists"]),
            "files": sum(len(p["files"]) for p in projects),
            "hot_files": sum(1 for p in projects for f in p["files"] if f["hotness"] >= 0.3),
        },
    }
    _CACHE["forest"] = (now, forest)
    return forest
