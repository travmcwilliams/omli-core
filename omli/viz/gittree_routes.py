"""Routes for /gittree — active branch-tree views (3D + static 2D) of a repo.

Sibling of :mod:`omli.viz.repos3d_routes`. Where repos3d renders one repo's
*file* tree, this renders its *branch* topology: every active/unmerged branch
forking off the trunk, the commits that haven't been merged, and each branch's
push/pull state (ahead/behind its remote upstream). Local branches plus
remote-only branches (``origin/*`` with no local checkout, shown ghosted).

Read-only Layer-B visualization: the project list comes from packs/projects.yaml
via the registry loader (Primitive 1 — zero project strings here), and every
number comes from read-only ``git`` subprocess calls. No artifacts are written,
no model is called, nothing mutates. The page's terminal composer reuses the
existing seeded-terminal handoff (``/project?id=..&task=1``) rather than adding a
new spawn path. APIRouter on the repos3d precedent; the sign-in gate applies.

Snapshots cost a handful of git calls per branch, so successful ones are cached
in-memory per repo path for a short TTL (``?refresh=1`` bypasses).
"""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from omli.viz.branch_health import (
    BranchHealthError,
    attach_health,
    load_branch_health_pack,
)

_REPO = Path(__file__).resolve().parents[2]

# Test seams — tests monkeypatch these.
REGISTRY_PATH = _REPO / "packs" / "projects.yaml"
PAGE_PATH = _REPO / "warehouse" / "gittree.html"
HEALTH_PACK_PATH = _REPO / "packs" / "branch_health.yaml"

MAX_BRANCH_COMMITS = 80   # unmerged commits listed per branch
MAX_TRUNK_RECENT = 60     # recent trunk commits for the spine
MAX_BRANCHES = 160        # payload cap so the scene stays renderable
CACHE_TTL_S = 180.0
_GIT_TIMEOUT_S = 30

_US = "\x1f"  # field separator inside a for-each-ref / log record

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


def detect_trunk(repo: Path) -> str:
    """The integration branch to measure 'unmerged' against.

    Prefer a local ``main``/``master``; else the remote's default branch
    (``origin/HEAD`` → ``origin/main`` → ``main``); else the current HEAD.
    """
    for cand in ("main", "master"):
        if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{cand}") is not None:
            return cand
    ref = (_git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD") or "").strip()
    if ref and "/" in ref:
        return ref.split("/", 1)[1]
    return (_git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or "main"


def parse_track(track: str) -> tuple[int, int]:
    """Parse ``%(upstream:track)`` — e.g. ``[ahead 3, behind 1]`` → ``(3, 1)``.

    ``[gone]`` (upstream deleted) and empty (no upstream) both yield ``(0, 0)``.
    """
    a = re.search(r"ahead (\d+)", track or "")
    b = re.search(r"behind (\d+)", track or "")
    return (int(a.group(1)) if a else 0, int(b.group(1)) if b else 0)


def _parse_commits(text: str | None) -> list[dict]:
    """Fold ``git log --format=%h%x1f%an%x1f%at%x1f%s`` into commit records."""
    commits: list[dict] = []
    for line in (text or "").splitlines():
        if not line:
            continue
        parts = line.split(_US, 3)
        if len(parts) != 4:
            continue
        sha, author, raw_ts, subject = parts
        try:
            ts = int(raw_ts)
        except ValueError:
            ts = 0
        commits.append({"sha": sha, "a": author, "t": ts, "m": subject})
    return commits


def _range_counts(repo: Path, trunk: str, ref: str) -> tuple[int, int]:
    """(behind, ahead) of *ref* relative to *trunk* via a symmetric rev-list."""
    lr = (_git(repo, "rev-list", "--left-right", "--count", f"{trunk}...{ref}") or "").strip()
    parts = lr.split()
    if len(parts) != 2:
        return (0, 0)
    try:
        return (int(parts[0]), int(parts[1]))  # left = trunk-only (behind), right = ref-only (ahead)
    except ValueError:
        return (0, 0)


def _branch_record(repo: Path, trunk: str, *, name: str, ref: str, kind: str,
                   is_head: bool, upstream: str | None, track: str,
                   last: dict) -> dict:
    """Assemble one branch's full record: sync state + unmerged commits."""
    behind, ahead = (0, 0) if ref == trunk else _range_counts(repo, trunk, ref)
    push, pull = parse_track(track)
    fork = None
    commits: list[dict] = []
    truncated = 0
    if ahead > 0:
        base = (_git(repo, "merge-base", trunk, ref) or "").strip()
        fork = base[:9] or None
        log = _git(
            repo, "log", f"-{MAX_BRANCH_COMMITS + 1}",
            f"--format=%h{_US}%an{_US}%at{_US}%s", f"{trunk}..{ref}",
        )
        commits = _parse_commits(log)
        if len(commits) > MAX_BRANCH_COMMITS:
            truncated = len(commits) - MAX_BRANCH_COMMITS
            commits = commits[:MAX_BRANCH_COMMITS]
    return {
        "name": name,
        "kind": kind,
        "is_head": is_head,
        "is_trunk": ref == trunk,
        "upstream": upstream or None,
        "gone": track.strip() == "[gone]",
        "push": push,
        "pull": pull,
        "ahead": ahead,
        "behind": behind,
        "merged": ahead == 0,
        "fork": fork,
        "last": last,
        "commits": commits,
        "truncated": truncated,
    }


def branch_graph(name: str, repo: Path) -> dict:
    """Trunk + active-branch topology for one repo, ready for the client."""
    fmt = (
        f"%(refname){_US}%(refname:short){_US}%(upstream:short){_US}%(upstream:track)"
        f"{_US}%(objectname:short){_US}%(committerdate:unix){_US}%(authorname)"
        f"{_US}%(HEAD){_US}%(contents:subject)"
    )
    raw = _git(repo, "for-each-ref", f"--format={fmt}", "refs/heads", "refs/remotes")
    if raw is None:
        return {"found": False, "error": "not a git repository (or git unavailable)"}

    trunk = detect_trunk(repo)
    head = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "").strip()

    local: list[dict] = []
    local_names: set[str] = set()
    remote_rows: list[tuple[str, dict]] = []  # (short_ref, last)

    for line in raw.splitlines():
        parts = line.split(_US, 8)
        if len(parts) != 9:
            continue
        full, short, upstream, track, sha, raw_ts, author, head_mark, subject = parts
        try:
            ts = int(raw_ts)
        except ValueError:
            ts = 0
        last = {"sha": sha, "a": author, "t": ts, "m": subject}
        if full.startswith("refs/remotes/"):
            # A remote-tracking ref (e.g. origin/foo). Defer — keep only the
            # ones with no local counterpart, resolved after all locals are in.
            if short.endswith("/HEAD"):
                continue
            remote_rows.append((short, last))
            continue
        # refs/heads/* — a local branch (may itself contain slashes, e.g. feat/x).
        local_names.add(short)
        local.append(
            _branch_record(
                repo, trunk, name=short, ref=short, kind="local",
                is_head=(head_mark == "*"), upstream=upstream, track=track, last=last,
            )
        )

    remote: list[dict] = []
    for short, last in remote_rows:
        bare = short.split("/", 1)[1] if "/" in short else short
        if bare in local_names:
            continue  # already represented by its local branch
        remote.append(
            _branch_record(
                repo, trunk, name=short, ref=short, kind="remote",
                is_head=False, upstream=None, track="", last=last,
            )
        )

    def _rank(b: dict) -> tuple:
        # trunk first; then local before remote; unmerged before merged; newest first.
        return (
            0 if b["is_trunk"] else 1,
            0 if b["kind"] == "local" else 1,
            0 if not b["merged"] else 1,
            -b["last"]["t"],
            b["name"],
        )

    branches = sorted(local + remote, key=_rank)
    truncated_branches = 0
    if len(branches) > MAX_BRANCHES:
        truncated_branches = len(branches) - MAX_BRANCHES
        branches = branches[:MAX_BRANCHES]

    trunk_recent = _parse_commits(
        _git(repo, "log", f"-{MAX_TRUNK_RECENT}",
             f"--format=%h{_US}%an{_US}%at{_US}%s", trunk)
    )

    snap = {
        "found": True,
        "name": name,
        "path": str(repo),
        "trunk": trunk,
        "head": head or "?",
        "branches": branches,
        "trunk_recent": trunk_recent,
        "truncated_branches": truncated_branches,
    }
    try:
        health_pack = load_branch_health_pack(HEALTH_PACK_PATH)
        attach_health(snap, health_pack)
    except BranchHealthError as exc:
        # Health is additive — topology still serves if the pack is missing/broken.
        snap["health_legend"] = {"error": str(exc)}
    return snap


@router.get("/gittree")
def gittree_page() -> FileResponse:
    """Active branch-tree views (3D + static 2D) of a chosen repository."""
    return FileResponse(PAGE_PATH)


@router.get("/api/gittree/repo/{name}")
def gittree_repo(name: str, refresh: int = 0) -> JSONResponse:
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

    snap = branch_graph(entry.name, repo)
    snap["generated_at"] = time.time()
    if snap.get("found"):
        _cache[entry.path] = (now, snap)
        return JSONResponse(snap)
    return JSONResponse(snap, status_code=422)
