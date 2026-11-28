"""Roadmap loader — a project's plan as sprints + requirements, for the timeline view.

Two sources, in priority order (Primitive 1: structured data is the state machine):

  1. A hub-owned roadmap YAML at `context/projects/<name>.roadmap.yaml`. The hub owns the
     plan as editable config, so the timeline is reliable and never depends on whatever
     ad-hoc markdown a given project happens to keep.
  2. Best-effort markdown scan of the project's own *PLAN* / *PHASE* / *TODO* / *ROADMAP*
     files (headings -> sprints, `- [ ]` / `- [x]` -> requirements) when no YAML exists.

Returns a normalized dict the GUI renders directly. No project names are hardcoded here;
the name + path are passed in (the registry is the only place names map to paths).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Optional

import yaml

from omli.context.composer import hub_root

# Normalized requirement / sprint states. Anything unrecognized falls back to "todo".
_STATES = {"done", "doing", "todo", "blocked", "wontdo"}
_STATE_ALIASES = {
    "complete": "done", "completed": "done", "finished": "done", "shipped": "done",
    "merged": "done", "x": "done", "✅": "done",
    "in_progress": "doing", "in-progress": "doing", "wip": "doing", "active": "doing",
    "started": "doing", "🚧": "doing",
    "planned": "todo", "backlog": "todo", "pending": "todo", "next": "todo", " ": "todo",
    "blocked": "blocked", "waiting": "blocked",
    "wontdo": "wontdo", "wont_do": "wontdo", "wont-do": "wontdo",
    "won't": "wontdo", "cancelled": "wontdo", "canceled": "wontdo",
    "declined": "wontdo", "deferred": "wontdo", "dropped": "wontdo", "⛔": "blocked",
}

# Project root files worth scanning when there's no structured roadmap.
_PLAN_HINTS = ("plan", "phase", "todo", "roadmap", "backlog", "sprint", "milestone", "tasks")
# Retro/postmortem docs LOOK like plans (they often carry "roadmap" in the name) but they
# describe finished work — scanning one fabricates empty-husk sprints (blg-8f2e2f8e5290).
# Deterministic exclusion, applied to the filename AND the file's first heading. "retro"
# also covers "retrospective". Kept in code beside _PLAN_HINTS: same rule, same home.
_RETRO_HINTS = ("retro", "postmortem", "post-mortem", "post_mortem")
_MAX_SCAN_FILES = 8
_MAX_REQS = 120


def _norm_state(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in _STATES:
        return s
    return _STATE_ALIASES.get(s, "todo")


def roadmap_path(project: str, hub: Optional[Path] = None) -> Path:
    return (hub or hub_root()) / "context" / "projects" / f"{project}.roadmap.yaml"


def has_roadmap(project: str, hub: Optional[Path] = None) -> bool:
    """A hub-owned roadmap is REQUIRED for every active project (the plan-of-record)."""
    return roadmap_path(project, hub).exists()


def roadmap_coverage(project_names, hub: Optional[Path] = None) -> dict:
    """Split a list of project names into those that have / lack a hub roadmap.

    OMLi treats a roadmap as mandatory scope-of-record: the ingest CLI fails when
    `missing` is non-empty so a project can't quietly enter the registry unscoped.
    """
    present, missing = [], []
    for name in project_names:
        (present if has_roadmap(name, hub) else missing).append(name)
    return {"present": present, "missing": missing,
            "total": len(present) + len(missing), "covered": len(present)}


# --------------------------------------------------------------------------- #
# Source 1: hub-owned structured YAML.
# --------------------------------------------------------------------------- #
def _from_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    sprints_out = []
    for sp in data.get("sprints", []) or []:
        reqs = []
        for r in sp.get("requirements", []) or []:
            if isinstance(r, str):
                reqs.append({"title": r, "status": "todo"})
            else:
                item = {"title": str(r.get("title", "")),
                        "status": _norm_state(r.get("status"))}
                dod = str(r.get("dod", "") or "").strip()
                if dod:  # optional testable definition of done (authored plans)
                    item["dod"] = dod
                ref = str(r.get("ref", "") or "").strip()
                if ref:  # delivery ref asserted by a commit trailer (omli.roadmap.reconcile)
                    item["ref"] = ref
                reqs.append(item)
        sprints_out.append({
            "name": str(sp.get("name", "Sprint")),
            "status": _norm_state(sp.get("status")),
            "goal": str(sp.get("goal", "") or ""),
            # Optional dedicated engine (omli.engines key) — "" means the caller's default.
            "engine": str(sp.get("engine", "") or ""),
            "requirements": reqs,
        })
    return {"source": "yaml", "sprints": sprints_out}


def set_requirement_status(project: str, sprint: str, title: str, status: str,
                           hub: Optional[Path] = None) -> bool:
    """Update one requirement's status in the hub-owned YAML roadmap (match by sprint+title).

    Only the structured YAML roadmap is writable (the markdown scan is read-only). A bare
    string requirement is promoted to a {title, status} mapping in place. Returns True iff a
    requirement actually changed state. The file is rewritten with yaml.safe_dump — key order
    is preserved; comments are not (roadmaps are data, not prose).
    """
    path = roadmap_path(project, hub)
    if not path.exists():
        return False
    status = _norm_state(status)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    changed = False
    for sp in data.get("sprints", []) or []:
        if str(sp.get("name", "")) != sprint:
            continue
        reqs = sp.get("requirements", []) or []
        for i, r in enumerate(reqs):
            rtitle = r if isinstance(r, str) else str(r.get("title", ""))
            if rtitle != title:
                continue
            cur = "todo" if isinstance(r, str) else _norm_state(r.get("status"))
            if cur == status:
                continue  # already in this state
            if isinstance(r, str):
                reqs[i] = {"title": r, "status": status}
            else:
                r["status"] = status
            changed = True
        sp["requirements"] = reqs
    if changed:
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                        encoding="utf-8")
    return changed


def requirement_titles(project: str, hub: Optional[Path] = None) -> list[str]:
    """Every requirement title already on this project's hub roadmap (any status).

    Used by the recommend/build-sprint restatement gate so a model cannot re-file
    work that is already on the plan-of-record. Generic: no project names, no
    status filter — tagging something ``done`` or ``todo`` does not make a
    restatement a new task.
    """
    rm = load_roadmap(project, None, hub)
    out: list[str] = []
    for sprint in rm.get("sprints") or []:
        for req in sprint.get("requirements") or []:
            title = str((req or {}).get("title") or "").strip()
            if title:
                out.append(title)
    return out


def add_sprint(project: str, name: str, requirements, *, goal: str = "",
               status: str = "todo", hub: Optional[Path] = None) -> dict:
    """Append a new sprint (name + goal + requirement titles) to the hub YAML roadmap.

    Creates `context/projects/<project>.roadmap.yaml` if none exists. The sprint name is
    de-duplicated against existing sprints. Requirements are written as {title, status:todo}
    mappings. Returns the sprint dict that was written (normalized).
    """
    path = roadmap_path(project, hub)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = data or {}
    data.setdefault("project", project)
    sprints = data.get("sprints") or []
    existing = {str(s.get("name", "")) for s in sprints}
    base, name, n = name, name, 2
    while name in existing:
        name, n = f"{base} ({n})", n + 1
    reqs = [{"title": str(t).strip(), "status": "todo"}
            for t in (requirements or []) if str(t).strip()]
    sprint = {"name": name, "status": _norm_state(status), "goal": str(goal or ""),
              "requirements": reqs}
    sprints.append(sprint)
    data["sprints"] = sprints
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return sprint


# --------------------------------------------------------------------------- #
# Source 2: best-effort markdown scan of the project's own plan files.
# --------------------------------------------------------------------------- #
_HEADING = re.compile(r"^(#{1,4})\s+(.*\S)\s*$")
_CHECKBOX = re.compile(r"^\s*[-*]\s+\[([ xX/~?-])\]\s+(.*\S)\s*$")
_BOX_STATE = {"x": "done", "/": "doing", "~": "doing", "-": "blocked", "?": "todo", " ": "todo"}


def _heading_status(text: str) -> Optional[str]:
    t = text.lower()
    if any(w in t for w in ("complete", "done", "shipped", "✅", "finished")):
        return "done"
    if any(w in t for w in ("in progress", "wip", "🚧", "current")):
        return "doing"
    if any(w in t for w in ("blocked", "⛔")):
        return "blocked"
    return None


def _scan_markdown(proj_dir: Path) -> dict:
    files = []
    # Plans live at the repo root OR under docs/ (many projects keep TASKS/ROADMAP there).
    candidates = sorted(proj_dir.glob("*.md")) + sorted((proj_dir / "docs").glob("*.md"))
    for p in candidates:
        low = p.name.lower()
        if any(h in low for h in _RETRO_HINTS):
            continue  # a retrospective/postmortem is a record of the past, not a plan
        if any(h in low for h in _PLAN_HINTS):
            files.append(p)
        if len(files) >= _MAX_SCAN_FILES:
            break
    if not files:
        return {"source": "none", "sprints": []}

    sprints: list[dict] = []
    total_reqs = 0
    for p in files:
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        # Title marker: a plan-named file that opens with a retro/postmortem heading is a
        # record of the past too — skip the whole file (same rule as the filename check).
        first_heading = next(
            (m.group(2) for m in map(_HEADING.match, lines) if m), "")
        if any(h in first_heading.lower() for h in _RETRO_HINTS):
            continue
        cur: Optional[dict] = None
        file_label = p.stem.replace("_", " ").replace("-", " ").strip()
        for ln in lines:
            mh = _HEADING.match(ln)
            if mh:
                title = mh.group(2).strip().lstrip("#").strip()
                if not title:
                    continue
                cur = {"name": title, "status": _heading_status(title) or "todo",
                       "goal": "", "requirements": [], "_file": file_label}
                sprints.append(cur)
                continue
            mc = _CHECKBOX.match(ln)
            if mc and total_reqs < _MAX_REQS:
                if cur is None:
                    cur = {"name": file_label or p.name, "status": "todo",
                           "goal": "", "requirements": [], "_file": file_label}
                    sprints.append(cur)
                st = _BOX_STATE.get(mc.group(1).lower(), "todo")
                cur["requirements"].append({"title": mc.group(2).strip(), "status": st})
                total_reqs += 1

    # Drop heading-only sprints that produced no requirements (pure prose noise),
    # but keep at least the headings of a file that had zero checkboxes anywhere.
    with_reqs = [s for s in sprints if s["requirements"]]
    if with_reqs:
        sprints = with_reqs
    else:
        sprints = sprints[:12]
    for s in sprints:
        s.pop("_file", None)
        # roll a sprint's status up from its requirements when it has them
        if s["requirements"]:
            s["status"] = _roll_status(s["requirements"])
    return {"source": "scanned", "sprints": sprints}


def _roll_status(reqs: list[dict]) -> str:
    states = [r["status"] for r in reqs]
    # wontdo is a closed disposition (not open work)
    if states and all(s in ("done", "wontdo") for s in states):
        return "done"
    if any(s in ("doing", "done") for s in states):
        return "doing"
    if any(s == "blocked" for s in states):
        return "blocked"
    return "todo"


# --------------------------------------------------------------------------- #
# Public entry point + summary stats.
# --------------------------------------------------------------------------- #
def _stats(sprints: list[dict]) -> dict:
    counts = {"done": 0, "doing": 0, "todo": 0, "blocked": 0, "wontdo": 0}
    for sp in sprints:
        for r in sp["requirements"]:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
    total = sum(counts.values())
    # closed = shipped or explicitly declined; both leave the open queue
    closed = counts["done"] + counts.get("wontdo", 0)
    pct = round(100 * closed / total) if total else 0
    return {"total": total, "pct": pct, **counts,
            "sprints": len(sprints),
            "sprints_done": sum(1 for s in sprints if s["status"] == "done")}


def load_roadmap(project: str, proj_dir: Optional[str | Path] = None,
                 hub: Optional[Path] = None) -> dict:
    """Load a project's roadmap (YAML first, markdown scan fallback) + summary stats."""
    rp = roadmap_path(project, hub)
    if rp.exists():
        out = _from_yaml(rp)
    elif proj_dir and Path(proj_dir).is_dir():
        out = _scan_markdown(Path(proj_dir))
    else:
        out = {"source": "none", "sprints": []}
    out["stats"] = _stats(out["sprints"])
    return out
