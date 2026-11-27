"""The seeded hand-off prompt — one builder for every surface that opens a terminal.

The Mind does not execute project work itself: it opens a real, interactive Claude Code
terminal in the project's dir, seeded with a ready-to-run prompt, and hands off. Every
surface that does that (Up-Next pool, activity feed, backlog) shapes its own card into
the same dict and renders it here, so a task reads identically wherever it was launched
from.

Fields (all optional but ``title``): ``project``, ``title``, ``detail`` (the full note
when the title is only a label), ``why``, ``ref`` (a provenance root worth citing),
``notes`` (operator comments, oldest first — newer than the task text and allowed to
correct or cancel it).
"""

from __future__ import annotations

from typing import Mapping, Sequence

_STEPS = (
    "1. Read CLAUDE.md (and any README/AGENTS notes) to load the project's conventions.",
    "2. Check the roadmap / plan of record and orient in the code before you edit.",
    "3. Implement the task end to end, matching the surrounding code's style and idioms.",
    "4. Verify it — run the tests or the app; don't just assume it works.",
    "5. Summarize what changed and stage a commit (don't push unless asked).",
)


def task_prompt(item: Mapping) -> str:
    """A complete, ready-to-run prompt for one task — everything Claude needs to take it
    end to end when the embedded terminal opens seeded with it."""
    project = (item.get("project") or "").strip() or "this project"
    title = (item.get("title") or "").strip() or "(untitled task)"
    detail = (item.get("detail") or "").strip()
    why = (item.get("why") or "").strip()
    ref = item.get("ref")
    lines = [
        f'You are working in the "{project}" project. Take the following task from start '
        f"to finish.",
        "",
        f"TASK: {title}",
    ]
    # Titles are often just a cased/truncated label cut from the note — only carry the
    # note when it actually says more.
    if detail and detail.casefold() != title.casefold() and not title.startswith(detail):
        lines.append(f"DETAIL: {detail}")
    if why:
        lines.append(f"WHY IT MATTERS: {why}")
    if ref:
        lines.append(f"REFERENCE: {ref}")
    # Last, so they are the freshest thing read before the steps: a task's text is written
    # once at file time and goes stale, while a note is why someone came back to it.
    notes = [str(n).strip() for n in _seq(item.get("notes")) if str(n).strip()]
    if notes:
        lines += ["", "OPERATOR NOTES — read these BEFORE starting. They were added after "
                  "the task text above and are newer than it: a note may correct, "
                  "narrow, or cancel the task. If one conflicts with the task text, the "
                  "note wins; if a note says the work is already done or blocked, verify "
                  "that against the repo and report back rather than re-doing it."]
        lines += [f"- {n}" for n in notes]
    lines += ["", "HOW TO PROCEED:", *_STEPS]
    return "\n".join(lines)


def _seq(value) -> Sequence:
    """Notes as a sequence — a bare string is one note, not a list of characters."""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value) if isinstance(value, (list, tuple)) else ()


_OPEN_TASK_CAP = 8   # enough to orient; the roadmap itself is the full list


def project_handoff(profile: Mapping) -> str:
    """The Collab tab's "pop out with context" seed — a whole-project hand-off.

    Shapes the profile ``build_project_profile`` assembles (id/label/path + roadmap)
    into the same item :func:`task_prompt` renders, so a project-level pop-out reads
    identically to every task-level hand-off: project overview, the active sprint and
    its open tasks, and a pointer to the hub-synced context file. Deterministic and
    read-only — no model call anywhere on this path.
    """
    pid = str(profile.get("id") or "").strip()
    label = str(profile.get("label") or "").strip()
    path = str(profile.get("path") or "").strip()
    roadmap = profile.get("roadmap") if isinstance(profile.get("roadmap"), Mapping) else {}
    stats = roadmap.get("stats") if isinstance(roadmap.get("stats"), Mapping) else {}
    sprints = [s for s in _seq(roadmap.get("sprints")) if isinstance(s, Mapping)]
    active = (next((s for s in sprints if s.get("status") == "doing"), None)
              or next((s for s in sprints if s.get("status") != "done"), None))

    overview = []
    if label and label != pid:
        overview.append(f"Project: {label}")
    if stats.get("total"):
        pct = stats.get("pct")
        overview.append(f"Plan of record: {stats.get('done', 0)}/{stats.get('total')} "
                        f"requirements done" + (f" ({pct}%)" if pct is not None else ""))
    title = "Orient in the project and pick up the next piece of roadmap work"
    why = ""
    if active is not None:
        name = str(active.get("name") or "").strip()
        if name:
            title = f"Pick up the active sprint: {name}"
        why = str(active.get("goal") or "").strip()
        open_tasks = [t for t in (str(r.get("title") or "").strip()
                                  for r in _seq(active.get("requirements"))
                                  if isinstance(r, Mapping) and r.get("status") != "done")
                      if t]
        if open_tasks:
            overview.append("Open tasks in this sprint: "
                            + "; ".join(open_tasks[:_OPEN_TASK_CAP]))
    base = path.rstrip("/\\")
    ref = f"{base}/.aimli/context.md (hub-synced project context)" if base else None
    return task_prompt({
        "project": pid or label,
        "title": title,
        "detail": "\n".join(overview),
        "why": why,
        "ref": ref,
    })
