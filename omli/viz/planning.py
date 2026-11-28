"""Project-plan analytics — pure, domain-free derivations for the interactive plan view.

Turns a project's already-loaded state (its roadmap of sprints + requirements, its recent
commit history, the latest work-assessment text, and the hub's learned lessons) into the
numbers the project page's plan renders:

  * points    — a deterministic, transparent story-point estimate per requirement / sprint
  * burndown  — remaining story points across the sprints in order (ideal vs actual)
  * velocity  — a deliberately rough "vibe-coded" throughput (requirements done / week)
  * risks     — the main risk parsed from the latest assessment + every blocked requirement
  * lessons   — the most relevant recent lessons for this project (or the latest overall)

Every function is a pure function of plain data — no I/O, no model calls, and no project
names (the caller passes the project id; nothing is hardcoded). That keeps it trivially
testable and inside core's domain-free contract. The impure glue (reading the artifact
store / lessons log) lives in omli.viz.project, mirroring how _git_log lives there.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

# A Fibonacci-ish point scale — the familiar planning-poker shape. Size maps onto it.
_POINT_SCALE: tuple[int, ...] = (1, 2, 3, 5, 8, 13)


def _next_point(p: int) -> int:
    """The next value up the Fibonacci scale (saturates at the top)."""
    for s in _POINT_SCALE:
        if s > p:
            return s
    return _POINT_SCALE[-1]


def requirement_points(title: str, status: str = "todo") -> int:
    """Deterministic story-point estimate for one requirement.

    Transparent heuristic — no model, no randomness, so the same requirement always
    yields the same number:

      * SIZE is proxied by how much the requirement says it does (word count), bucketed
        onto the Fibonacci scale: terse items are small, sprawling ones are large.
      * STATUS adds one uncertainty step for *blocked* work, whose remaining effort is by
        definition unknown (a blocker usually hides extra work).
    """
    words = len((title or "").split())
    if words <= 2:
        pts = 1
    elif words <= 4:
        pts = 2
    elif words <= 7:
        pts = 3
    elif words <= 11:
        pts = 5
    else:
        pts = 8
    if str(status) == "blocked":
        pts = _next_point(pts)
    return pts


def estimate_points(roadmap: dict) -> dict:
    """Estimate story points for every requirement, rolled up per sprint and overall.

    Returns per-sprint totals (points / done_points / remaining_points) plus the grand
    totals. "done_points" only counts requirements whose status is ``done``; everything
    else is still outstanding work and counts toward "remaining".
    """
    sprints_out: list[dict] = []
    total = done = 0
    for sp in (roadmap or {}).get("sprints", []) or []:
        reqs_out: list[dict] = []
        s_total = s_done = 0
        for r in sp.get("requirements", []) or []:
            title = str(r.get("title", ""))
            status = str(r.get("status", "todo"))
            pts = requirement_points(title, status)
            reqs_out.append({"title": title, "status": status, "points": pts})
            s_total += pts
            if status in ("done", "wontdo"):
                s_done += pts
        sprints_out.append({
            "name": str(sp.get("name", "")),
            "status": str(sp.get("status", "todo")),
            "points": s_total,
            "done_points": s_done,
            "remaining_points": s_total - s_done,
            "requirements": reqs_out,
        })
        total += s_total
        done += s_done
    return {"sprints": sprints_out, "total": total, "done": done,
            "remaining": total - done}


def burndown(points: dict) -> dict:
    """Remaining story points across the sprints in order — the classic burndown shape.

    The x-axis is sprint boundaries: index 0 is the start (nothing burned), index i is the
    state after sprint i. Two series of length n+1:

      * ideal  — a straight line from the total down to zero, one equal step per sprint.
      * actual — the total minus the cumulative *done* points burned through sprint i, so
                 a sprint that finished little leaves the line high (behind the ideal).

    Empty / point-less plans return empty series so the chart can render a graceful blank.
    """
    sprints = (points or {}).get("sprints", []) or []
    total = (points or {}).get("total", 0)
    n = len(sprints)
    if n == 0 or total == 0:
        return {"labels": [], "ideal": [], "actual": [], "total": total, "n": n}
    labels = ["start"]
    ideal = [float(total)]
    actual = [float(total)]
    cum_done = 0
    for i, sp in enumerate(sprints, start=1):
        cum_done += sp.get("done_points", 0)
        labels.append(sp.get("name", ""))
        ideal.append(round(total * (n - i) / n, 2))
        actual.append(round(total - cum_done, 2))
    return {"labels": labels, "ideal": ideal, "actual": actual, "total": total, "n": n}


def _parse_iso(s: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(s))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def velocity(roadmap: dict, commits: list[dict],
             points: Optional[dict] = None) -> dict:
    """A deliberately rough "vibe-coded" throughput estimate.

    NOT classic estimation: it divides the requirements (and points) already marked done
    by the span of the project's *recent* commit history — completed work over recent
    wall-clock weeks. The span is floored at one week so a single burst of same-day
    commits can't explode the rate. With fewer than two dated commits there's no span to
    measure, so the per-week figures are None and only the raw counts are reported.
    """
    stats = (roadmap or {}).get("stats", {}) or {}
    done = stats.get("done", 0)
    done_points = (points or {}).get("done", 0)

    dts = sorted(d for d in (_parse_iso(c.get("when", "")) for c in (commits or [])) if d)
    weeks: Optional[float] = None
    if len(dts) >= 2:
        span_days = (dts[-1] - dts[0]).days
        weeks = max(span_days / 7.0, 1.0)  # floor at one week; a burst shouldn't inflate

    per_week = round(done / weeks, 2) if weeks else None
    points_per_week = round(done_points / weeks, 2) if weeks else None
    if per_week is not None:
        basis = (f"{done} requirement(s) done over ~{round(weeks, 1)} week(s) of recent "
                 f"commit history ({len(dts)} dated commits)")
    elif done:
        basis = f"{done} requirement(s) done, but too little commit history to date a rate"
    else:
        basis = "no completed requirements yet"
    return {
        "label": "vibe-coded velocity",
        "done": done,
        "done_points": done_points,
        "commits": len(dts),
        "span_weeks": round(weeks, 1) if weeks else None,
        "per_week": per_week,
        "points_per_week": points_per_week,
        "basis": basis,
        "note": ("rough, vibe-coded — completed work over the span of recent commits, "
                 "not a calibrated estimate"),
    }


# Sentence-ish split: on terminators or newlines.
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
_RISK_WORD = re.compile(r"\brisks?\b", re.IGNORECASE)
_LABELLED_RISK = re.compile(
    r"(?:main|key|primary|biggest|top|chief|major)\s+risk\b[:\s\-—]+(.+?)(?:[.!?\n]|$)",
    re.IGNORECASE,
)
# Leading connector words to trim off a labelled-risk capture ("risk IS …", "risk: OF …").
_RISK_LEADIN = re.compile(
    r"^(?:is|are|was|were|remains?|will\s+be|would\s+be|here\s+is|lies\s+in|of)\b[:\s\-—]*",
    re.IGNORECASE,
)


def main_risk_sentence(text: Optional[str]) -> Optional[str]:
    """Pull the project's headline risk out of a free-text assessment.

    Prefers an explicitly labelled phrase ("main/key/biggest risk: …"), trimming a leading
    connector ("…risk IS x" -> "x"); otherwise returns the first sentence that mentions a
    risk. None when the text says nothing about risk.
    """
    if not text:
        return None
    m = _LABELLED_RISK.search(text)
    if m and m.group(1).strip():
        cand = _RISK_LEADIN.sub("", m.group(1).strip()).strip()
        if cand:
            return cand
    for sent in _SENT_SPLIT.split(text):
        s = sent.strip()
        if s and _RISK_WORD.search(s):
            return s
    return None


def blocked_requirements(roadmap: dict) -> list[dict]:
    """Every blocked requirement as {sprint, title} pairs (a live, structural risk)."""
    out: list[dict] = []
    for sp in (roadmap or {}).get("sprints", []) or []:
        for r in sp.get("requirements", []) or []:
            if str(r.get("status", "")) == "blocked":
                out.append({"sprint": str(sp.get("name", "")),
                            "title": str(r.get("title", ""))})
    return out


def extract_risks(assessment_text: Optional[str], blocked: list[dict]) -> dict:
    """Surface the project's risks: the assessed headline risk + all blocked work."""
    main = main_risk_sentence(assessment_text)
    blocked = [{"sprint": b.get("sprint", ""), "title": b.get("title", "")}
               for b in (blocked or [])]
    return {"main_risk": main, "blocked": blocked,
            "count": len(blocked) + (1 if main else 0)}


def select_lessons(lessons: list[dict], project_id: str, limit: int = 5) -> list[dict]:
    """Pick the most relevant recent lessons: this project's first, else the latest overall.

    A lesson is "relevant" when its ``project`` matches; those are preferred and flagged.
    When the project has none of its own, the freshest lessons across the hub are shown as
    a fallback (still useful context). Sorted newest-first by ``created_at``.
    """
    items = [l for l in (lessons or []) if (l or {}).get("text")]
    matched = [l for l in items if l.get("project") == project_id]
    pool = matched if matched else items
    pool = sorted(pool, key=lambda l: str(l.get("created_at", "")), reverse=True)[:limit]
    return [{
        "text": str(l.get("text", "")),
        "category": str(l.get("category", "")),
        "project": str(l.get("project", "")),
        "tags": list(l.get("tags", []) or []),
        "created_at": str(l.get("created_at", "")),
        "relevant": l.get("project") == project_id,
    } for l in pool]


def build_plan(roadmap: dict, commits: list[dict], assessment_text: Optional[str],
               lessons: list[dict], project_id: str) -> dict:
    """Assemble the whole interactive-plan payload from already-loaded project state."""
    points = estimate_points(roadmap)
    return {
        "points": points,
        "burndown": burndown(points),
        "velocity": velocity(roadmap, commits, points),
        "risks": extract_risks(assessment_text, blocked_requirements(roadmap)),
        "lessons": select_lessons(lessons, project_id),
    }
