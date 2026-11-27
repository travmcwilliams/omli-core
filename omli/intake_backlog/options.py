"""Grounded per-item clarify suggestions — deterministic floor, read-only, no writes.

The clarify checklist tells a human what a backlog item still owes; this module tells the
UI what the hub already knows, so the answers become picks instead of blank inputs. All
sources are things the project already owns: its backlog vocabulary, its roadmap
plan-of-record (including the DoD "Done when …" lines), the TF-IDF corpus over its repo
(``omli.mindmap.retrieve``), and the Tag Registry's suggest gate.

Providers are generic capabilities keyed by id; ``packs/backlog_intake.yaml`` decides which
question carries which id (its ``dynamic:`` key). Unknown ids resolve to ``[]`` — fail-soft:
suggestions are advisory, so a pack typo degrades to today's blank input, never a blocked
card (pack *structure* errors already fail loud in ``load_checklist``).

The ``generate`` seam is accepted but UNUSED in v1 (reserved for a gate-sandwiched rerank,
``omli/mindmap/expand.py`` pattern); the deterministic path is the product. Suggestions are
clickable proposals only — the human's click or typing is the decision (Primitive 5).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from omli.context.composer import hub_root
from omli.dump.tags import TagRegistryView, load_registry_view
from omli.intake_backlog.clarify import Checklist, load_checklist
from omli.intake_backlog.store import load_backlog
from omli.mindmap.retrieve import _tokens, retrieve
from omli.roadmap.collect import project_dir

Generate = Callable[[str], str]

_MAX_SUBS = 12
_HINT_CLAMP = 200
_SNIPPET_HINTS = 2
_RELATED_REQS = 3


def _catchall_group() -> str:
    """The builder's catch-all sprint group — never a real sub-scope suggestion."""
    from omli.intake_backlog.build import DEFAULT_GROUP
    return DEFAULT_GROUP


def _roadmap(project: str, hub: Optional[Path]) -> dict:
    from omli.viz.roadmap import load_roadmap
    return load_roadmap(project, project_dir(project, hub), hub)


@dataclass(frozen=True)
class _Ctx:
    """Everything a provider may ground in — computed once per call."""
    text: str
    project: str
    hub: Optional[Path]
    k: int
    roadmap: dict
    backlog: dict
    root: Path


def _ci_dedup(values: list[str], cap: int) -> list[str]:
    """Case-insensitive dedup keeping first-seen casing, then a hard cap."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        v = " ".join(str(v).split()).strip()
        if not v or v.lower() in seen:
            continue
        seen.add(v.lower())
        out.append(v)
    return out[:cap]


def _subscopes(ctx: _Ctx) -> list[str]:
    """Sub-scope vocabulary the project already uses (text-independent).

    Union of every backlog item's ``scope.sub`` (all statuses — a clarifying item's sub is
    still vocabulary) and the "<sub> — " sprint-name prefixes the roadmap builder writes.
    """
    subs: list[str] = []
    for e in ctx.backlog.get("items") or []:
        if isinstance(e, dict):
            sub = str((e.get("scope") or {}).get("sub", "")).strip()
            if sub:
                subs.append(sub)
    catchall = _catchall_group().lower()
    for sp in ctx.roadmap.get("sprints") or []:
        name = str(sp.get("name", ""))
        if " — " in name:
            prefix = name.split(" — ", 1)[0].strip()
            if prefix and prefix.lower() != catchall:
                subs.append(prefix)
    return sorted(_ci_dedup(subs, _MAX_SUBS), key=str.lower)


def _scored_requirements(ctx: _Ctx) -> list[dict]:
    """Roadmap requirements ranked by lexical overlap with the note (score >= 1)."""
    note = set(_tokens(ctx.text))
    if not note:
        return []
    scored: list[dict] = []
    for sp in ctx.roadmap.get("sprints") or []:
        for req in sp.get("requirements") or []:
            title = str(req.get("title", ""))
            dod = str(req.get("dod", "") or "")
            score = len(note & set(_tokens(f"{title} {dod}")))
            if score >= 1:
                scored.append({"title": title, "dod": dod,
                               "status": str(req.get("status", "")),
                               "sprint": str(sp.get("name", "")), "score": score})
    scored.sort(key=lambda r: -r["score"])
    return scored


def _goal_hints(ctx: _Ctx) -> list[str]:
    """Grounded "what does done look like" drafts, best-evidence first.

    DoD lines of overlapping requirements (already verifiable end states), then matched
    open requirement titles (editable drafts), then leading sentences of the top repo
    snippets. Deterministic; empty for a blank note.
    """
    if not _tokens(ctx.text):
        return []
    hints: list[str] = []
    matched = _scored_requirements(ctx)
    hints.extend(r["dod"] for r in matched if r["dod"])
    hints.extend(r["title"] for r in matched
                 if not r["dod"] and r["status"] in ("todo", "doing"))
    try:
        snippets = retrieve(ctx.text, k=3, root=ctx.root)
    except Exception:
        snippets = []
    for s in snippets[:_SNIPPET_HINTS]:
        first = str(s.get("snippet", "")).split(". ")[0].strip()
        if first:
            hints.append(first[:140])
    return _ci_dedup([h[:_HINT_CLAMP] for h in hints], ctx.k)


def _related(ctx: _Ctx) -> list[dict]:
    """The "is this already planned?" strip: matched requirements, then repo snippets."""
    out: list[dict] = []
    for r in _scored_requirements(ctx)[:_RELATED_REQS]:
        out.append({"kind": "requirement", "title": r["title"], "status": r["status"],
                    "sprint": r["sprint"], "score": r["score"]})
    if _tokens(ctx.text):
        try:
            snippets = retrieve(ctx.text, k=ctx.k, root=ctx.root)
        except Exception:
            snippets = []
        for s in snippets:
            if len(out) >= ctx.k:
                break
            out.append({"kind": "snippet", "title": str(s.get("title", "")),
                        "snippet": str(s.get("snippet", "")),
                        "source": str(s.get("source", "")),
                        "score": float(s.get("score", 0.0))})
    return out[: ctx.k]


_PROVIDERS: dict[str, Callable[[_Ctx], list[str]]] = {
    "subscopes": _subscopes,
    "goal-hints": _goal_hints,
}


def clarify_options(
    text: str,
    project: str,
    *,
    hub: Optional[Path] = None,
    k: int = 6,
    generate: Optional[Generate] = None,     # v2 rerank seam — unused in v1 (deterministic)
    checklist: Optional[Checklist] = None,
    tags_view: Optional[TagRegistryView] = None,
) -> dict[str, Any]:
    """Grounded suggestion options for one dumped note in one project. Read-only.

    Returns ``{"project", "options": {provider_id: [...]}, "related": [...],
    "suggested_tags": [...], "source": "offline"}``. Every source degrades to empty
    lists when the project has no roadmap/backlog or the note is blank.
    """
    checklist = checklist or load_checklist()
    tags_view = tags_view if tags_view is not None else load_registry_view()
    project = str(project).strip()
    root = Path(project_dir(project, hub) or (hub or hub_root()))
    ctx = _Ctx(text=str(text or ""), project=project, hub=hub, k=k,
               roadmap=_roadmap(project, hub), backlog=load_backlog(project, hub),
               root=root)

    options: dict[str, list[str]] = {}
    for q in checklist.questions:
        if q.dynamic and q.dynamic not in options:
            options[q.dynamic] = _PROVIDERS.get(q.dynamic, lambda _ctx: [])(ctx)

    return {
        "project": project,
        "options": options,
        "related": _related(ctx),
        "suggested_tags": tags_view.suggest(ctx.text, k=5),
        "source": "offline",
    }
