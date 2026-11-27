"""Is a project's roadmap drifting from what its repo actually did? — pure assessment.

A hub-owned roadmap (`context/projects/<name>.roadmap.yaml`) carries no timestamp, so
"when was the plan last revised" is read from the roadmap file's own mtime. "How much has
happened since" is read from the project's git history. The verdict is a pure function of
those two facts:

  * missing — no roadmap file at all (nothing scopes the project).
  * stale   — real work landed after the plan was last touched:
              either a lot of commits (>= STALE_COMMITS) since the roadmap's mtime,
              or some commits AND the plan is old (>= STALE_DAYS since its mtime).
  * fresh   — the plan still reflects the repo.

Only `assess` (and its git/fs helpers) touch the outside world; the verdict logic in
`_verdict` is pure and unit-tested directly.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from omli.viz.roadmap import roadmap_path

# A plan is stale when this many commits have landed since it was last revised …
STALE_COMMITS = 15
# … or when at least one commit landed AND the plan is at least this old (days).
STALE_DAYS = 45


def _git(args: list[str], cwd: str | Path) -> Optional[str]:
    """Run a git command in cwd; return trimmed stdout, or None on any failure."""
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def _is_git_repo(proj_dir: str | Path) -> bool:
    return _git(["rev-parse", "--is-inside-work-tree"], proj_dir) == "true"


def commits_since(proj_dir: str | Path, since: datetime) -> Optional[int]:
    """Count commits on HEAD authored/committed after `since`. None if not a git repo."""
    if not _is_git_repo(proj_dir):
        return None
    iso = since.astimezone(timezone.utc).isoformat()
    out = _git(["rev-list", "--count", "HEAD", f"--since={iso}"], proj_dir)
    if out is None:
        return None
    try:
        return int(out)
    except ValueError:
        return None


def _verdict(has_roadmap: bool, commits: Optional[int], days_old: Optional[float],
             *, stale_commits: int, stale_days: int) -> str:
    """Pure staleness rule over (roadmap present?, commits-since, plan age in days)."""
    if not has_roadmap:
        return "missing"
    c = commits or 0
    d = days_old or 0.0
    if c >= stale_commits:
        return "stale"
    if c >= 1 and d >= stale_days:
        return "stale"
    return "fresh"


def assess(project: str, proj_dir: Optional[str | Path], hub: Optional[Path] = None,
           *, now: Optional[datetime] = None,
           stale_commits: int = STALE_COMMITS, stale_days: int = STALE_DAYS) -> dict:
    """Assess one project's roadmap freshness. Grounded in the roadmap mtime + git log.

    Returns a dict: {project, path, has_roadmap, roadmap_mtime, days_since_revised,
    commits_since_revised, verdict, thresholds}. Never raises; a project with no git repo
    simply reports commits_since_revised=None and is judged on presence + age only.
    """
    now = now or datetime.now(timezone.utc)
    rp = roadmap_path(project, hub)
    has_rm = rp.exists()

    revised: Optional[datetime] = None
    days_old: Optional[float] = None
    if has_rm:
        revised = datetime.fromtimestamp(rp.stat().st_mtime, tz=timezone.utc)
        days_old = (now - revised).total_seconds() / 86400.0

    commits: Optional[int] = None
    if has_rm and proj_dir and Path(proj_dir).is_dir() and revised is not None:
        commits = commits_since(proj_dir, revised)

    verdict = _verdict(has_rm, commits, days_old,
                       stale_commits=stale_commits, stale_days=stale_days)

    return {
        "project": project,
        "path": str(proj_dir) if proj_dir else None,
        "roadmap_file": str(rp),
        "has_roadmap": has_rm,
        "roadmap_mtime": revised.isoformat() if revised else None,
        "days_since_revised": round(days_old, 1) if days_old is not None else None,
        "commits_since_revised": commits,
        "verdict": verdict,
        "thresholds": {"stale_commits": stale_commits, "stale_days": stale_days},
    }
