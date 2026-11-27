"""Gather everything OMLi already knows about a project into one fact bundle.

A dossier is only as good as its inputs. This module is the single read path that
collects a project's facts from the hub's own structured knowledge — the ingested
CanonicalInput (README summary, languages, dependencies, layout, recent commits, code
census), the latest assessment on its artifact chain, its roadmap plan-of-record, and
any genesis-authored SRS/overlay already on disk. No project names are hardcoded; the
name is the key. Pure reads — the only writer in this package is the generator.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional

from omli.context.generate import latest_assessment, latest_canonical_input
from omli.viz.roadmap import load_roadmap


class NoInputError(LookupError):
    """Raised when a project has no ingested CanonicalInput (nothing to build from)."""


@dataclass(frozen=True)
class ProjectFacts:
    """A read-only snapshot of what OMLi knows about one project."""

    id: str
    name: str
    path: str
    summary: str = ""
    languages: List[str] = field(default_factory=list)
    dependencies: List[str] = field(default_factory=list)
    layout: List[str] = field(default_factory=list)
    recent_commits: List[str] = field(default_factory=list)
    code_census: dict[str, Any] = field(default_factory=dict)
    source_files: int = 0
    assessment: str = ""
    roadmap: dict[str, Any] = field(default_factory=dict)
    completion: int = 0
    current_sprint: Optional[dict[str, Any]] = None
    existing_srs: str = ""
    existing_overlay: str = ""

    @property
    def primary_language(self) -> str:
        return self.languages[0] if self.languages else "Python"

    @property
    def top_dependencies(self) -> List[str]:
        return self.dependencies[:8]

    @property
    def is_python(self) -> bool:
        return not self.languages or any(x.lower() == "python" for x in self.languages)

    @property
    def has_ci(self) -> bool:
        norm = {x.rstrip("/").lower() for x in self.layout}
        return bool(norm & {".github", ".gitlab-ci.yml", "azure-pipelines.yml"})

    @property
    def has_tests(self) -> bool:
        norm = {x.rstrip("/").lower() for x in self.layout}
        return bool(norm & {"tests", "test", "spec"})


def _readme_summary(readme: str, cap: int = 600) -> str:
    """First real paragraph of a README (headings/badges/rules dropped)."""
    if not readme:
        return ""
    paras: List[str] = []
    buf: List[str] = []
    for raw in str(readme).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or set(line) <= set("=-*_ "):
            if buf:
                paras.append(" ".join(buf))
                buf = []
            continue
        buf.append(line)
    if buf:
        paras.append(" ".join(buf))
    summary = next((p for p in paras if p), "")
    return summary[:cap].rstrip() + "…" if len(summary) > cap else summary


def _current_sprint(roadmap: dict[str, Any]) -> Optional[dict[str, Any]]:
    sprints = roadmap.get("sprints") or []
    for sp in sprints:
        if sp.get("status") == "doing":
            return sp
    for sp in sprints:
        if sp.get("status") in ("todo", "blocked"):
            return sp
    return sprints[-1] if sprints else None


def _read_if(path: Path, cap: int = 8000) -> str:
    try:
        return path.read_text(encoding="utf-8")[:cap] if path.exists() else ""
    except OSError:
        return ""


def gather_facts(project: str, store, hub: Path) -> ProjectFacts:
    """Collect the fact bundle for ``project`` from the hub's stored knowledge.

    Raises :class:`NoInputError` when the project has never been ingested.
    """
    root = latest_canonical_input(project, store)
    if root is None:
        raise NoInputError(f"no ingested CanonicalInput for project {project!r}")
    p = dict(getattr(root, "payload", {}) or {})
    assessment = latest_assessment(root, store) or ""
    roadmap = load_roadmap(project, p.get("path"), Path(hub)) or {}
    stats = roadmap.get("stats") or {}
    code = p.get("code") or {}

    ctx = Path(hub) / "context" / "projects"
    return ProjectFacts(
        id=project,
        name=str(p.get("name") or project),
        path=str(p.get("path") or ""),
        summary=_readme_summary(p.get("readme", "")),
        languages=[str(x) for x in (p.get("languages") or [])],
        dependencies=[str(x) for x in (p.get("dependencies") or [])],
        layout=[str(x) for x in (p.get("layout") or [])],
        recent_commits=[str(x) for x in (p.get("recent_commits") or [])][:6],
        code_census=dict(code.get("by_language") or {}),
        source_files=int(code.get("source_files") or 0),
        assessment=assessment,
        roadmap=roadmap,
        completion=int(stats.get("pct") or 0),
        current_sprint=_current_sprint(roadmap),
        existing_srs=_read_if(ctx / f"{project}.srs.md"),
        existing_overlay=_read_if(ctx / f"{project}.md"),
    )
