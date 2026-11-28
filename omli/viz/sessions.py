"""Agent-session status board — live terminals + a short history of recent ones.

Four read-only layers, all readable without elevation and modeled on ``sshmon.py``
(best-effort: nothing here raises; a failed probe omits its section):

  * live index   — one file per *running* Claude process under
                   ``~/.claude/sessions/<pid>.json`` (Claude Code writes it while the
                   session is tracked and removes it on clean exit). Gives the live
                   ``status`` (busy/idle), derived ``name``, pid, cwd, and timestamps —
                   the "running vs awaiting-input" signal.
  * grok live    — ``~/.grok/active_sessions.json`` (pid + cwd + session id) plus
                   ``~/.grok/sessions/<urlencoded-cwd>/<id>/summary.json`` for titles.
                   The warehouse default engine is Grok; a board that only lists
                   Claude silently drops every current session.
  * git state    — for each live session's working directory: branch, dirty count,
                   ahead/behind upstream, and whether the branch is ahead of the default
                   branch (main/master) and therefore "waiting to merge". Pure local git,
                   one ``status --porcelain=v2`` + one ``rev-list`` per distinct cwd,
                   behind a short TTL cache so many open pages don't re-spawn git.
  * closed       — recent Claude transcripts (``~/.claude/projects/<slug>/<id>.jsonl``)
                   and Grok summaries, whose session is no longer live. Closed rows are
                   *covered* per registered project (``packs/projects.yaml``): a project
                   that has any session on disk always contributes at least one row, so
                   a missing project means it has no session, not that a global recency
                   cap skipped it.

This is Layer-B tooling telemetry (how the work is being made), not an OMLi artifact —
it observes session files, never the artifact chain, and never mutates. Project names
come from the registry (data); this module never names one.
"""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from omli.ingest.registry import ProjectEntry, load_project_registry
from omli.logdb.transcripts import default_transcripts_root, discover_transcripts

try:                                    # liveness check only — degrade if unavailable
    import psutil
except Exception:                       # pragma: no cover - psutil is a hard dep here
    psutil = None                       # type: ignore

# How far the head-read of a closed transcript goes when hunting for its title/metadata
# (the summary + first prompt live near the top; reading the whole file would be wasteful).
_HEAD_BYTES = 24_576
_TITLE_CAP = 120
_CLOSED_LIMIT = 24
_PER_PROJECT = 1

_REPO = Path(__file__).resolve().parents[2]
_PROJECTS_YAML = _REPO / "packs" / "projects.yaml"

# Per-directory git-state cache: git is a subprocess spawn, so one probe per window no
# matter how many open pages poll (same rationale as sshmon.py's event-log cache).
_GIT_TTL_S = 5.0
_git_cache: Dict[str, Dict[str, Any]] = {}


def default_sessions_index_root() -> Path:
    """Where Claude Code writes one JSON file per currently-tracked session."""
    return Path.home() / ".claude" / "sessions"


def default_grok_home() -> Path:
    """Grok Build TUI home (active_sessions.json + sessions/<cwd>/<id>/)."""
    return Path.home() / ".grok"


def default_projects_yaml() -> Path:
    """Project registry — the only place a concrete project path is named."""
    return _PROJECTS_YAML


# --------------------------------------------------------------------------- #
# layer 1 — live session index
# --------------------------------------------------------------------------- #
def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _alive(pid: Any) -> bool:
    """True if the process still exists (stale index files linger after a crash)."""
    if psutil is None:
        return True
    try:
        return psutil.pid_exists(int(pid))
    except Exception:
        return True


def read_live_index(root: Optional[Path] = None) -> List[dict]:
    """Every currently-tracked session whose process is still alive, newest-updated first."""
    root = root or default_sessions_index_root()
    if not root.is_dir():
        return []
    out = []
    for p in root.glob("*.json"):
        d = _read_json(p)
        if d and d.get("sessionId") and _alive(d.get("pid")):
            out.append(d)
    out.sort(key=lambda d: d.get("updatedAt") or 0, reverse=True)
    return out


# --------------------------------------------------------------------------- #
# layer 1b — grok live + closed summaries
# --------------------------------------------------------------------------- #
def _norm_path(value: str) -> str:
    raw = (value or "").replace("\\", "/").rstrip("/")
    if not raw:
        return ""
    try:
        return str(Path(value).expanduser()).replace("\\", "/").rstrip("/").lower()
    except Exception:
        return raw.lower()


def claude_slug_for(path: str) -> str:
    """Claude Code's on-disk project-dir name for a working path.

    ``D:/work/OMLi`` → ``D--work-OMLi``; ``C:/Users/me/my-app`` → ``C--Users-me-my-app``.
    Used to cover a registered project even when a transcript's head has no cwd.
    """
    p = (path or "").replace("\\", "/").rstrip("/")
    if len(p) >= 2 and p[1] == ":":
        return f"{p[0]}--{p[3:].replace('/', '-')}"
    return p.replace("/", "-") if p else ""


def project_for_slug(slug: str, entries: tuple[ProjectEntry, ...] | list[ProjectEntry]) -> str:
    """Registry name whose encoded path equals this Claude project-dir slug."""
    if not slug:
        return ""
    for entry in entries:
        if claude_slug_for(entry.path) == slug:
            return entry.name
    return ""


def match_project(cwd: str, entries: tuple[ProjectEntry, ...] | list[ProjectEntry]) -> str:
    """Longest registered path prefix wins. Empty when cwd matches nothing."""
    needle = _norm_path(cwd)
    if not needle:
        return ""
    best = ""
    best_len = -1
    for entry in entries:
        ep = _norm_path(entry.path)
        if not ep:
            continue
        if needle == ep or needle.startswith(ep + "/"):
            if len(ep) > best_len:
                best_len = len(ep)
                best = entry.name
    return best


def project_for_cwd(cwd: str, entries: tuple[ProjectEntry, ...] | list[ProjectEntry] | None = None) -> str:
    """Registry name when the cwd sits under a registered path; else the folder leaf."""
    if entries is None:
        entries = load_registry_entries()
    name = match_project(cwd, entries)
    if name:
        return name
    return Path(cwd).name if cwd else ""


def load_registry_entries(path: Optional[Path] = None) -> tuple[ProjectEntry, ...]:
    """Every registry row (including skip:true) — skip is about ingest, not listing."""
    src = path or default_projects_yaml()
    try:
        return load_project_registry(src).entries
    except Exception:
        return ()


def read_grok_active(path: Optional[Path] = None) -> List[dict]:
    """Live Grok sessions from active_sessions.json whose pid is still alive."""
    src = path or (default_grok_home() / "active_sessions.json")
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("session_id"):
            continue
        if not _alive(item.get("pid")):
            continue
        out.append({
            "sessionId": str(item.get("session_id")),
            "pid": item.get("pid"),
            "cwd": str(item.get("cwd") or ""),
            "status": "idle",
            "name": "",
            "startedAt": item.get("opened_at") or "",
            "updatedAt": item.get("opened_at") or "",
            "engine": "grok",
        })
    return out


def discover_grok_summaries(root: Optional[Path] = None) -> List[Path]:
    """Every Grok ``summary.json`` under ``root/<urlencoded-cwd>/<session-id>/``."""
    root = root or (default_grok_home() / "sessions")
    if not root.is_dir():
        return []
    out: List[Path] = []
    try:
        for cwd_dir in root.iterdir():
            if not cwd_dir.is_dir():
                continue
            for sess in cwd_dir.iterdir():
                summary = sess / "summary.json"
                if sess.is_dir() and summary.is_file():
                    out.append(summary)
    except Exception:
        return out
    return out


def _grok_summary_meta(path: Path) -> dict:
    data = _read_json(path) or {}
    info = data.get("info") if isinstance(data.get("info"), dict) else {}
    sid = str(info.get("id") or path.parent.name)
    cwd = str(info.get("cwd") or "")
    title = str(data.get("generated_title") or data.get("session_summary") or "").strip()
    return {
        "session": sid,
        "cwd": cwd,
        "title": title,
        "branch": str(data.get("head_branch") or ""),
        "start": str(data.get("created_at") or ""),
        "ended": str(data.get("last_active_at") or data.get("updated_at") or ""),
        "engine": "grok",
    }


def cover_projects(
    rows: List[dict],
    *,
    project_names: List[str],
    per_project: int = _PER_PROJECT,
    limit: int = _CLOSED_LIMIT,
) -> List[dict]:
    """Guarantee ``per_project`` newest rows per named project that has any, then fill.

    The fill pass respects ``limit``. Coverage itself is allowed to exceed ``limit`` —
    that is the point of the guarantee. ``rows`` must already be newest-first.
    """
    picked: List[dict] = []
    seen: set[str] = set()
    by: Dict[str, List[dict]] = {}
    for row in rows:
        by.setdefault(str(row.get("project") or ""), []).append(row)
    for name in project_names:
        for row in by.get(name, [])[: max(0, per_project)]:
            sid = str(row.get("session") or "")
            if sid and sid not in seen:
                picked.append(row)
                seen.add(sid)
    for row in rows:
        if len(picked) >= limit:
            break
        sid = str(row.get("session") or "")
        if sid and sid not in seen:
            picked.append(row)
            seen.add(sid)
    return picked


# --------------------------------------------------------------------------- #
# layer 2 — git state per working directory
# --------------------------------------------------------------------------- #
def _run_git(cwd: str, args: List[str], timeout: float = 4.0) -> Optional[str]:
    try:
        r = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def _ahead_of_default(cwd: str) -> tuple[Optional[str], int]:
    """(default-branch name, commits HEAD is ahead of it), trying main then master."""
    for cand in ("main", "master"):
        c = _run_git(cwd, ["rev-list", "--count", f"{cand}..HEAD"])
        if c is not None and c.strip().isdigit():
            return cand, int(c.strip())
    return None, 0


def _probe_git(cwd: str) -> Optional[dict]:
    """One live git sample for a working directory, or None when it is not a repo."""
    out = _run_git(cwd, ["status", "--porcelain=v2", "--branch"])
    if out is None:
        return None
    branch = ""
    upstream: Optional[str] = None
    ahead = behind = dirty = 0
    for line in out.splitlines():
        if line.startswith("# branch.head "):
            branch = line[len("# branch.head "):].strip()
        elif line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream "):].strip() or None
        elif line.startswith("# branch.ab "):
            for tok in line[len("# branch.ab "):].split():
                if tok.startswith("+"):
                    ahead = int(tok[1:] or 0)
                elif tok.startswith("-"):
                    behind = int(tok[1:] or 0)
        elif line and not line.startswith("#"):
            dirty += 1                  # 1/2/u/? entry — a changed or untracked path
    detached = branch in ("", "(detached)")
    default, ahead_main = ("", 0) if detached else _ahead_of_default(cwd)
    waiting = bool(default and branch and branch != default and ahead_main > 0)
    return {
        "is_repo": True,
        "branch": "" if detached else branch,
        "detached": detached,
        "default": default,
        "dirty": dirty,
        "upstream": upstream,
        "no_upstream": upstream is None,
        "ahead": ahead,
        "behind": behind,
        "ahead_main": ahead_main,
        "waiting_merge": waiting,
    }


def git_state(cwd: str) -> Optional[dict]:
    """Cached ``_probe_git`` — one spawn per cwd per ``_GIT_TTL_S`` window."""
    if not cwd:
        return None
    now = time.monotonic()
    hit = _git_cache.get(cwd)
    if hit and (now - hit["t"]) < _GIT_TTL_S:
        return hit["value"]
    value = _probe_git(cwd)
    _git_cache[cwd] = {"t": now, "value": value}
    return value


# --------------------------------------------------------------------------- #
# layer 3 — recent closed sessions (transcript head-reads)
# --------------------------------------------------------------------------- #
def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except Exception:
        return 0.0


def _iso(epoch: float) -> str:
    if not epoch:
        return ""
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    except Exception:
        return ""


def _ms_iso(ms: Any) -> str:
    try:
        return _iso(float(ms) / 1000.0)
    except Exception:
        return ""


def _when_iso(value: Any) -> str:
    """Accept Claude's epoch-ms or an already-ISO timestamp."""
    if value is None or value == "":
        return ""
    if isinstance(value, str) and not value.replace(".", "", 1).isdigit():
        return value
    return _ms_iso(value)


def _head_meta(path: Path) -> dict:
    """Session id / cwd / branch / title from the head of a transcript (cheap read)."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            chunk = fh.read(_HEAD_BYTES)
    except Exception:
        return {}
    session = cwd = branch = start = title = None
    first_user: Optional[str] = None
    for line in chunk.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except Exception:              # truncated trailing line in the capped read
            continue
        if not isinstance(raw, dict):
            continue
        rtype = raw.get("type")
        if rtype == "summary" and not title:
            title = str(raw.get("summary") or "").strip() or None
        if raw.get("sessionId") and not session:
            session = str(raw.get("sessionId"))
        # Header records (mode / permission-mode) carry sessionId but no cwd —
        # take each field from the first record that actually has it.
        if session:
            cwd = cwd or str(raw.get("cwd") or "") or None
            branch = branch or str(raw.get("gitBranch") or "") or None
            start = start or str(raw.get("timestamp") or "") or None
        if rtype == "user" and first_user is None:
            content = (raw.get("message") or {}).get("content")
            if isinstance(content, str):
                first_user = content
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        first_user = str(part.get("text") or "")
                        break
        if session and cwd and title and first_user:
            break
    if not title and first_user:
        title = " ".join(first_user.split())[:_TITLE_CAP]
    return {"session": session, "cwd": cwd or "", "branch": branch or "",
            "start": start or "", "title": title}


# --------------------------------------------------------------------------- #
# assembled sample
# --------------------------------------------------------------------------- #
def _open_row(d: dict, *, entries: tuple[ProjectEntry, ...] | list[ProjectEntry] | None = None) -> dict:
    cwd = str(d.get("cwd") or "")
    status = str(d.get("status") or "")
    sid = str(d.get("sessionId") or "")
    engine = str(d.get("engine") or "claude")
    return {
        "session": sid,
        "short": sid[:8],
        "name": d.get("name") or "",
        "pid": d.get("pid"),
        "cwd": cwd,
        "project": project_for_cwd(cwd, entries),
        "engine": engine,
        "status": status,
        "live": "running" if status == "busy" else "awaiting",
        "version": d.get("version") or "",
        "entrypoint": d.get("entrypoint") or "",
        "kind": d.get("kind") or "",
        "started": _when_iso(d.get("startedAt")),
        "updated": _when_iso(d.get("updatedAt")),
        "git": git_state(cwd),
    }


def read_sessions(
    closed_limit: int = _CLOSED_LIMIT,
    *,
    registry_entries: tuple[ProjectEntry, ...] | list[ProjectEntry] | None = None,
    grok_home: Optional[Path] = None,
) -> dict:
    """One live sample for the sessions page. Never raises; a failed layer degrades."""
    now = time.time()
    entries = list(registry_entries) if registry_entries is not None else list(load_registry_entries())
    registered = [e.name for e in entries]

    live = read_live_index()
    for row in live:
        row.setdefault("engine", "claude")
    grok_live = read_grok_active((grok_home or default_grok_home()) / "active_sessions.json")
    # Grok wins on the same session id (the default interactive engine).
    grok_ids = {str(d.get("sessionId")) for d in grok_live}
    live = [d for d in live if str(d.get("sessionId")) not in grok_ids] + grok_live
    live_ids = {str(d.get("sessionId")) for d in live}
    open_rows = [_open_row(d, entries=entries) for d in live]

    closed_candidates: List[dict] = []
    try:
        paths = [p for p in discover_transcripts(default_transcripts_root())
                 if p.stem not in live_ids]
        by_slug: Dict[str, List[Path]] = {}
        for p in paths:
            by_slug.setdefault(p.parent.name, []).append(p)
        selected: set[Path] = set()
        for entry in entries:
            group = by_slug.get(claude_slug_for(entry.path), [])
            if group:
                selected.add(max(group, key=_safe_mtime))
        for p in sorted(paths, key=_safe_mtime, reverse=True):
            if len(selected) >= closed_limit + len(entries):
                break
            selected.add(p)
        for p in selected:
            meta = _head_meta(p)
            sid = meta.get("session") or p.stem
            if sid in live_ids:
                continue
            cwd = meta.get("cwd") or ""
            project = project_for_cwd(cwd, entries) if cwd else project_for_slug(p.parent.name, entries)
            if not project:
                project = project_for_slug(p.parent.name, entries) or (Path(cwd).name if cwd else "")
            closed_candidates.append({
                "session": sid,
                "short": str(sid)[:8],
                "cwd": cwd,
                "project": project,
                "engine": "claude",
                "title": meta.get("title") or "",
                "branch": meta.get("branch") or "",
                "started": meta.get("start") or "",
                "ended": _iso(_safe_mtime(p)),
                "_sort": _safe_mtime(p),
            })
    except Exception:
        pass

    try:
        summaries = discover_grok_summaries((grok_home or default_grok_home()) / "sessions")
        by_dir: Dict[str, List[Path]] = {}
        for summary in summaries:
            by_dir.setdefault(summary.parent.parent.name, []).append(summary)
        selected_g: set[Path] = set()
        for entry in entries:
            encoded = None
            for key in by_dir:
                if _norm_path(unquote(key)) == _norm_path(entry.path):
                    encoded = key
                    break
            if encoded and by_dir[encoded]:
                selected_g.add(max(by_dir[encoded], key=_safe_mtime))
        for summary in sorted(summaries, key=_safe_mtime, reverse=True):
            if len(selected_g) >= closed_limit + len(entries):
                break
            selected_g.add(summary)
        for summary in selected_g:
            meta = _grok_summary_meta(summary)
            sid = meta.get("session") or ""
            if not sid or sid in live_ids:
                continue
            cwd = meta.get("cwd") or ""
            if not cwd:
                try:
                    cwd = unquote(summary.parent.parent.name)
                except Exception:
                    cwd = ""
            closed_candidates.append({
                "session": sid,
                "short": str(sid)[:8],
                "cwd": cwd,
                "project": project_for_cwd(cwd, entries),
                "engine": "grok",
                "title": meta.get("title") or "",
                "branch": meta.get("branch") or "",
                "started": meta.get("start") or "",
                "ended": str(meta.get("ended") or "") or _iso(_safe_mtime(summary)),
                "_sort": _safe_mtime(summary),
            })
    except Exception:
        pass

    closed_candidates.sort(key=lambda r: r.get("_sort") or 0, reverse=True)
    closed_rows = cover_projects(
        closed_candidates, project_names=registered, limit=closed_limit,
    )
    for row in closed_rows:
        row.pop("_sort", None)

    counts = {
        "open": len(open_rows),
        "running": sum(1 for r in open_rows if r["live"] == "running"),
        "awaiting": sum(1 for r in open_rows if r["live"] == "awaiting"),
        "dirty": sum(1 for r in open_rows if (r["git"] or {}).get("dirty")),
        "waiting_merge": sum(1 for r in open_rows if (r["git"] or {}).get("waiting_merge")),
        "closed": len(closed_rows),
    }
    return {"time": now, "open": open_rows, "closed": closed_rows, "counts": counts}


# --------------------------------------------------------------------------- #
# FLOOR F4 — append-only session merge + persisted human work mode
# --------------------------------------------------------------------------- #
# Merge records live in a JSONL log under var/ (gitignored). Transcript files
# are never opened for write. Work mode is UI state (like the throttle dial),
# not an artifact — human-set, never self-tuned.
_MERGES_FILE = _REPO / "var" / "session_merges.jsonl"
_WORK_MODE_FILE = _REPO / "var" / "work_mode.json"
WORK_MODES = ("background", "terminal")
DEFAULT_WORK_MODE = "terminal"


def merge_sessions(a: str, b: str, *, log: Optional[Path] = None) -> dict:
    """Append a merge record linking two session ids. Transcripts are not rewritten."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "a": str(a).strip(),
        "b": str(b).strip(),
        "kind": "session_merge",
    }
    path = log if log is not None else _MERGES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def get_work_mode(*, path: Optional[Path] = None) -> dict:
    """The saved work mode (background|terminal), or the terminal default."""
    p = path if path is not None else _WORK_MODE_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        mode = str((data or {}).get("mode") or "")
        if mode in WORK_MODES:
            return {"ok": True, "mode": mode}
    except (OSError, ValueError, TypeError):
        pass
    return {"ok": True, "mode": DEFAULT_WORK_MODE}


def set_work_mode(mode: str, *, path: Optional[Path] = None) -> dict:
    """Persist background|terminal. Raises ValueError on anything else."""
    cleaned = str(mode or "").strip().lower()
    if cleaned not in WORK_MODES:
        raise ValueError("mode must be background or terminal")
    p = path if path is not None else _WORK_MODE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"mode": cleaned}, indent=2), encoding="utf-8")
    return {"ok": True, "mode": cleaned}
