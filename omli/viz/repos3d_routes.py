"""Routes for /repos3d — rotatable WebGL views of every registered repository.

Read-only Layer-B visualization: the project list comes from packs/projects.yaml
via the registry loader (Primitive 1 — zero project strings here), and each
repo's shape comes from read-only git subprocess calls (tracked files plus a
capped newest-N commit window for per-file activity heat). No artifacts are
written, no model is called, nothing mutates. APIRouter on the attention/lessons
precedent; the sign-in gate middleware applies.

Snapshots cost a subprocess sweep + a stat per file, so successful ones are
cached in-memory per repo path for a short TTL (``?refresh=1`` bypasses).
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

_REPO = Path(__file__).resolve().parents[2]

# Test seams — tests monkeypatch these.
REGISTRY_PATH = _REPO / "packs" / "projects.yaml"
PAGE_PATH = _REPO / "warehouse" / "repos3d.html"

MAX_COMMITS = 400   # activity window: the newest N commits feed per-file heat
MAX_FILES = 6000    # payload cap so the scene stays renderable on big repos
CACHE_TTL_S = 180.0
_GIT_TIMEOUT_S = 30

_HDR = "\x01"  # marks commit-header lines in the --name-only log stream

_cache: dict[str, tuple[float, dict]] = {}

router = APIRouter()


def _git(repo: Path, *args: str) -> str | None:
    """Run a read-only git command in *repo*; None on any failure."""
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def parse_activity_log(text: str) -> dict[str, dict]:
    """Fold ``git log --format=%x01%an%x09%at%x09%s --name-only`` output into
    per-file activity: commit count in the window plus the newest touching
    commit's author/timestamp/subject (the log is newest-first, so the first
    sighting of a path IS its latest touch)."""
    stats: dict[str, dict] = {}
    author = subject = ""
    ts = 0
    for line in text.splitlines():
        if line.startswith(_HDR):
            parts = line[1:].split("\t", 2)
            if len(parts) == 3:
                author, raw_ts, subject = parts
                try:
                    ts = int(raw_ts)
                except ValueError:
                    ts = 0
            continue
        path = line.strip()
        if not path:
            continue
        rec = stats.get(path)
        if rec is None:
            stats[path] = {"c": 1, "a": author, "t": ts, "m": subject}
        else:
            rec["c"] += 1
    return stats


def repo_snapshot(name: str, repo: Path) -> dict:
    """Tracked-file tree + activity heat for one repo, ready for the client."""
    files_raw = _git(repo, "ls-files", "-z")
    if files_raw is None:
        return {"found": False, "error": "not a git repository (or git unavailable)"}

    paths = [p for p in files_raw.split("\0") if p]
    log_raw = _git(
        repo, "log", f"-{MAX_COMMITS}", "--format=%x01%an%x09%at%x09%s", "--name-only"
    ) or ""
    activity = parse_activity_log(log_raw)

    truncated = 0
    if len(paths) > MAX_FILES:
        # Keep every file with window activity, then fill the quota in path order.
        hot = [p for p in paths if p in activity]
        cold = [p for p in paths if p not in activity]
        keep = hot[:MAX_FILES]
        keep += cold[: MAX_FILES - len(keep)]
        truncated = len(paths) - len(keep)
        paths = keep

    files = []
    for p in paths:
        try:
            size = (repo / p).stat().st_size
        except OSError:
            size = 0
        rec: dict = {"p": p, "s": size}
        act = activity.get(p)
        if act:
            rec.update(act)
        files.append(rec)

    branch = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()
    total = (_git(repo, "rev-list", "--count", "HEAD") or "").strip()
    authors: dict[str, int] = {}
    for a in (_git(repo, "log", f"-{MAX_COMMITS}", "--format=%an") or "").splitlines():
        if a:
            authors[a] = authors.get(a, 0) + 1

    return {
        "found": True,
        "name": name,
        "path": str(repo),
        "branch": branch or "?",
        "total_commits": int(total) if total.isdigit() else None,
        "window_commits": log_raw.count(_HDR),
        "truncated_files": truncated,
        "contributors": sorted(authors.items(), key=lambda kv: (-kv[1], kv[0])),
        "files": files,
    }


@router.get("/repos3d")
def repos3d_page() -> FileResponse:
    """Rotatable 3D views of every registered repository."""
    return FileResponse(PAGE_PATH)


@router.get("/api/repos3d/projects")
def repos3d_projects() -> JSONResponse:
    from omli.ingest.registry import load_project_registry

    reg = load_project_registry(REGISTRY_PATH)
    projects = []
    for e in reg.entries:
        root = Path(e.path)
        available = root.is_dir()
        projects.append(
            {
                "name": e.name,
                "path": e.path,
                "skip": e.skip,
                "reason": e.reason,
                "available": available,
                # .git may be a file (worktrees), so exists() not is_dir()
                "git": available and (root / ".git").exists(),
            }
        )
    return JSONResponse({"registry_version": reg.version, "projects": projects})


@router.get("/api/repos3d/repo/{name}")
def repos3d_repo(name: str, refresh: int = 0) -> JSONResponse:
    from omli.ingest.registry import load_project_registry

    reg = load_project_registry(REGISTRY_PATH)
    entry = next((e for e in reg.entries if e.name == name), None)
    if entry is None:
        return JSONResponse(
            {"found": False, "error": f"unknown project {name!r}"}, status_code=404
        )
    repo = Path(entry.path)
    if not repo.is_dir():
        return JSONResponse(
            {"found": False, "error": "project path not present on this machine"},
            status_code=404,
        )

    now = time.monotonic()
    hit = _cache.get(entry.path)
    if hit and not refresh and now - hit[0] < CACHE_TTL_S:
        return JSONResponse(hit[1])

    snap = repo_snapshot(entry.name, repo)
    snap["generated_at"] = time.time()
    if snap.get("found"):
        _cache[entry.path] = (now, snap)
        return JSONResponse(snap)
    return JSONResponse(snap, status_code=422)
