"""Git-activity watcher — surface real project work on the Mind, no project code required.

This is the "log-watching" activation path: a background thread polls every registered
project's git (new commits + uncommitted edits) and emits activity beacons to the local
Mind, so a project lights up and heats while you commit or edit it — without that project
importing OMLi, calling a beacon, or matching a port. Purely read-only (git reads + stat).

It posts to 127.0.0.1:$OMLI_PORT/api/activity, the same channel beacons use; the server
exports its actual bound port into $OMLI_PORT at startup, so the watcher always reaches the
server it runs inside, regardless of which port that is.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_STATE_FILE = _ROOT / "var" / "watch_state.json"

_thread: threading.Thread | None = None
_stop = threading.Event()


def _port() -> str:
    return os.environ.get("OMLI_PORT", "8077")


def _post(project: str, action: str, status: str, detail: str = "") -> None:
    rec = {"project": project, "action": action, "status": status, "detail": detail}
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{_port()}/api/activity",
            data=json.dumps(rec).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=1.5).read()
    except Exception:
        pass  # server momentarily down — caught next cycle


def _git(path: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def _projects() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        from omli.ingest.registry import load_project_registry
        reg = load_project_registry(_ROOT / "packs" / "projects.yaml")
        # .git is a DIR in a normal clone but a FILE in a linked worktree — accept both.
        out = [(e.name, e.path) for e in reg.active
               if (Path(e.path) / ".git").exists()]
    except Exception:
        out = []
    if (_ROOT / ".git").exists():
        out.append(("omli", str(_ROOT)))  # watch the hub itself too
    return out


def _head(path: str) -> str | None:
    return (_git(path, "rev-parse", "HEAD").strip() or None)


def _new_commits(path: str, since: str | None) -> list[tuple[str, str]]:
    rng = f"{since}..HEAD" if since else "-1"
    out = _git(path, "log", "--pretty=%H%x1f%s", rng)
    rows = []
    for ln in out.splitlines():
        h, _, s = ln.partition("\x1f")
        if h:
            rows.append((h, s))
    return rows


def _dirty_files(path: str) -> list[str]:
    out = _git(path, "status", "--porcelain")
    files = []
    for ln in out.splitlines():
        f = ln[3:].strip().strip('"')
        if "->" in f:               # renames: "old -> new"
            f = f.split("->")[-1].strip()
        if f:
            files.append(os.path.join(path, f))
    return files


def _max_mtime(files: list[str]) -> float:
    mx = 0.0
    for f in files[:300]:
        try:
            mx = max(mx, os.path.getmtime(f))
        except OSError:
            pass
    return mx


def _load_state() -> dict:
    try:
        return json.loads(_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(s: dict) -> None:
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps(s), encoding="utf-8")
    except Exception:
        pass


def poll_once(state: dict) -> dict:
    """One sweep: announce new commits and active edits per project. Returns updated state."""
    now = time.time()
    for name, path in _projects():
        st = state.setdefault(name, {})
        if "head" not in st:                       # first sight → seed, don't backfill
            st["head"] = _head(path)
            st["edit_mtime"] = now
            continue
        head = _head(path)
        if head and head != st.get("head"):
            for h, subj in reversed(_new_commits(path, st.get("head"))):
                _post(name, "commit", "done", ("commit: " + subj)[:90])
            st["head"] = head
        dirty = _dirty_files(path)
        if dirty:
            mx = _max_mtime(dirty)
            if mx and mx > st.get("edit_mtime", 0):
                _post(name, "editing", "progress",
                      f"{len(dirty)} uncommitted change" + ("s" if len(dirty) != 1 else ""))
                st["edit_mtime"] = mx
    return state


def _loop(interval: float) -> None:
    state = _load_state()
    while not _stop.is_set():
        try:
            state = poll_once(state)
            _save_state(state)
        except Exception:
            pass
        _stop.wait(interval)


def start(interval: float = 25.0) -> None:
    """Start the watcher thread (no-op if disabled via OMLI_WATCH=0 or already running)."""
    global _thread
    if os.environ.get("OMLI_WATCH", "1") == "0":
        return
    try:
        interval = float(os.environ.get("OMLI_WATCH_INTERVAL", interval))
    except ValueError:
        pass
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(interval,), daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
