"""Procedural, context-aware next-step suggestions for a project.

Reads a project's real situation — the roadmap (sprints + requirement lanes), the active
sprint, blocked/in-progress/to-do items, recent commits, and hub-context sync state — and
deterministically derives a ranked list of concrete next steps. Each suggestion is grounded
("based on sprint X / a blocked item / stale commits"), so it's a retrieval-grounded
procedure, not a canned list. An optional LLM pass (server `/suggest_ai`) refines these.

Pure and domain-free: it takes the already-built project profile pieces and returns data.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional


def _days_since(iso: str) -> Optional[int]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, (datetime.now(timezone.utc) - dt).days)


def _lane(sprints: list[dict], status: str) -> list[tuple[str, str]]:
    """(sprint_name, requirement_title) pairs whose requirement is in `status`."""
    return [(s.get("name", "?"), r.get("title", "?"))
            for s in sprints for r in (s.get("requirements") or [])
            if r.get("status") == status]


def build_suggestions(roadmap: dict, context: dict, vcs: dict,
                      fingerprint: dict, project_id: str) -> list[dict[str, Any]]:
    """Derive ranked next-step suggestions from the project's plan + context state."""
    sprints = (roadmap or {}).get("sprints", []) or []
    stats = (roadmap or {}).get("stats", {}) or {}
    out: list[dict[str, Any]] = []

    def add(title, why, priority, tag, ref=None):
        out.append({"title": title, "why": why, "priority": priority, "tag": tag, "ref": ref})

    # No plan yet → the single most useful step is to make one.
    if not sprints:
        add(f"Author a roadmap (context/projects/{project_id}.roadmap.yaml)",
            "no plan found — add sprints + requirements so suggestions can be generated",
            1, "plan")
        return out

    # The active sprint: the one in progress, else the first not-yet-done.
    active = (next((s for s in sprints if s.get("status") == "doing"), None)
              or next((s for s in sprints if s.get("status") != "done"), None))
    active_name = active.get("name") if active else None

    blocked = _lane(sprints, "blocked")
    doing = _lane(sprints, "doing")
    todo = _lane(sprints, "todo")

    # 1) Blocked work is the top priority — it stalls everything downstream.
    for sp, t in blocked[:3]:
        add(f"Unblock: {t}", f"blocked in “{sp}”", 1, "blocked", sp)

    # 2) Finish what's already in progress — current sprint first.
    doing_sorted = sorted(doing, key=lambda x: 0 if x[0] == active_name else 1)
    for sp, t in doing_sorted[:3]:
        pri = 1 if sp == active_name else 2
        add(f"Finish: {t}", f"in progress in “{sp}”", pri, "doing", sp)

    # 3) Start the next open item in the current sprint.
    if active_name:
        act_todo = [t for (sp, t) in todo if sp == active_name]
        if act_todo:
            add(f"Start: {act_todo[0]}",
                f"next open requirement in the current sprint “{active_name}”",
                2, "todo", active_name)
        reqs = active.get("requirements") or []
        done_n = sum(1 for r in reqs if r.get("status") == "done")
        if reqs and done_n < len(reqs) and done_n / len(reqs) >= 0.8:
            add(f"Close out sprint “{active_name}”",
                f"{done_n}/{len(reqs)} done — only {len(reqs) - done_n} left",
                2, "sprint", active_name)

    # 4) If the current sprint has no open work, tee up the next sprint.
    if active and not [t for (sp, t) in todo + doing if sp == active_name]:
        idx = sprints.index(active)
        nxt = next((s for s in sprints[idx + 1:] if s.get("status") != "done"), None)
        if nxt:
            first = next((r.get("title") for r in (nxt.get("requirements") or [])
                          if r.get("status") != "done"), None)
            if first:
                add(f"Begin sprint “{nxt.get('name')}”: {first}",
                    f"current sprint “{active_name}” has no open items", 2, "sprint",
                    nxt.get("name"))

    # 5) Momentum: stale repo.
    commits = (vcs or {}).get("commits", []) or []
    if commits:
        days = _days_since(commits[0].get("when", ""))
        if days is not None and days >= 14:
            add(f"Regain momentum — no commits in {days} days",
                f"last commit {commits[0].get('when', '')[:10]}", 2, "momentum")

    # 6) Context hygiene.
    sy = (context or {}).get("synced", {}) or {}
    if sy.get("in_project") is False:
        add("Connect the project to hub context (aimli init)",
            "no .aimli context synced yet", 3, "context")
    elif sy.get("up_to_date") is False:
        add("Sync the latest hub context into the project",
            "project is on an older context version", 3, "context")

    # 7) Everything done → plan the next milestone.
    if stats.get("total", 0) > 0 and stats.get("done") == stats.get("total"):
        add("Plan the next milestone — all tracked requirements are done",
            "100% complete across all sprints", 1, "sprint")

    # Rank by priority, de-dup by title, cap.
    seen: set[str] = set()
    ranked: list[dict[str, Any]] = []
    for s in sorted(out, key=lambda s: s["priority"]):
        k = s["title"].lower()
        if k in seen:
            continue
        seen.add(k)
        ranked.append(s)
    return ranked[:7]


def assemble_context(profile: dict) -> str:
    """Build the retrieval bundle handed to the LLM for grounded refinement (RAG)."""
    rm = profile.get("roadmap", {}) or {}
    st = rm.get("stats", {}) or {}
    lines = [f"PROJECT: {profile.get('label') or profile.get('id')}",
             f"plan: {st.get('done', 0)}/{st.get('total', 0)} requirements done "
             f"({st.get('pct', 0)}%), {st.get('blocked', 0)} blocked, "
             f"{st.get('doing', 0)} in progress.", "", "SPRINTS:"]
    for s in rm.get("sprints", []) or []:
        reqs = s.get("requirements") or []
        lines.append(f"- [{s.get('status')}] {s.get('name')}: "
                     + "; ".join(f"({r.get('status')}) {r.get('title')}" for r in reqs))
    commits = (profile.get("vcs", {}) or {}).get("commits", []) or []
    if commits:
        lines += ["", "RECENT COMMITS:"]
        lines += [f"- {c.get('subject', '')}" for c in commits[:5]]
    sugg = profile.get("suggestions", []) or []
    if sugg:
        lines += ["", "PROCEDURAL SUGGESTIONS (refine/expand these):"]
        lines += [f"- {s['title']} — {s['why']}" for s in sugg]
    ctx = profile.get("context", {}) or {}
    if ctx.get("preview"):
        lines += ["", "PROJECT CONTEXT (excerpt):", ctx["preview"][:600]]
    return "\n".join(lines)
