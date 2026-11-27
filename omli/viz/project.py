"""Per-project profile — everything the project drill-down page renders, from real state.

Assembles four views for one project, all derived from genuine OMLi state (no mock data):

  * breakdown  — path, on-disk size, 30-day usage, recent git commits
  * roadmap    — sprints + requirements timeline (omli.viz.roadmap)
  * context    — the composed hub context this project receives (omli.context) + sync state
  * fingerprint— an "agent profile" computed from the project's events in a real RunHarness
                 pass (models used, escalation/gate-pass rates, confidence, tokens) plus
                 recent activity beacons, reduced to 0..1 radar dimensions.

Domain-free: the project is addressed by id (its registry name); nothing here hardcodes a
project. Heavy bits (the harness pass, family walk) are cached for the process lifetime.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Optional

from omli.context.composer import compose, context_dir, hub_root
from omli.viz.cicd import scan_cicd
from omli.viz.harness import RunHarness
from omli.viz.roadmap import load_roadmap
from omli.viz.topology import _load_cfg, build_family_metrics

_HUB = hub_root()
_ACTIVITY = _HUB / "var" / "activity.jsonl"
_ARTIFACTS = _HUB / "var" / "artifacts.jsonl"
_LESSONS = _HUB / "var" / "lessons.jsonl"
_LESSONS_MD = Path(__file__).resolve().parents[1] / "conversation" / "LESSONS.md"

# cache the (somewhat expensive) full harness pass; refresh=True recomputes.
_EVENTS_CACHE: dict[str, Any] = {"events": None}


def _events(refresh: bool = False) -> list[dict]:
    if _EVENTS_CACHE["events"] is None or refresh:
        _EVENTS_CACHE["events"] = RunHarness().compute_events()
    return _EVENTS_CACHE["events"]


def _family(project_id: str) -> Optional[dict]:
    for f in build_family_metrics():
        if f.get("id") == project_id:
            return f
    return None


def _registry_icon(project_id: str) -> str:
    """Identity mark from packs/projects.yaml, or empty if unset / unloadable."""
    try:
        from omli.ingest import load_project_registry
        for entry in load_project_registry(_HUB / "packs" / "projects.yaml").entries:
            if entry.name == project_id:
                return (entry.icon or "").strip()
    except Exception:
        return ""
    return ""


def _platform_meta(project_id: str) -> dict:
    cfg = _load_cfg().get("platforms", {}) or {}
    pc = cfg.get(project_id, {})
    icon = _registry_icon(project_id) or pc.get("icon") or "📦"
    return {"label": pc.get("label", project_id), "icon": icon,
            "role": pc.get("role", "product")}


def _fallback_path(project_id: str) -> Optional[str]:
    """Path for projects that aren't ingested families: packs/projects.yaml (the
    phone book) first, then an optional ``path`` on the platform's topology.yaml
    entry. Data names the target, never this code (P1)."""
    try:
        from omli.context.composer import hub_root
        from omli.ingest import load_project_registry
        reg = load_project_registry(hub_root() / "packs" / "projects.yaml")
        for e in reg.active:
            if e.name == project_id and Path(e.path).is_dir():
                return str(e.path)
    except Exception:
        pass
    p = ((_load_cfg().get("platforms", {}) or {}).get(project_id, {}) or {}).get("path")
    return str(p) if p and Path(p).is_dir() else None


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #
def _git_log(path: str, n: int = 8) -> list[dict]:
    """Recent commits with per-commit numstat: files touched, +/- lines, and
    lines-changed per top-level dir (``dirs``) so the UI can chart churn."""
    if not (path and Path(path, ".git").is_dir()):
        return []
    fmt = "%x1e%h%x1f%s%x1f%cI%x1f%an"
    try:
        r = subprocess.run(["git", "-C", path, "log", f"-n{n}",
                            f"--pretty=format:{fmt}", "--numstat"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        if r.returncode != 0:
            return []
    except Exception:
        return []
    out = []
    for rec in r.stdout.split("\x1e"):
        head, _, body = rec.strip("\n").partition("\n")
        parts = head.split("\x1f")
        if len(parts) < 4:
            continue
        c = {"hash": parts[0], "subject": parts[1], "when": parts[2],
             "author": parts[3], "files": 0, "adds": 0, "dels": 0,
             "dirs": {}}
        for ln in body.splitlines():
            cols = ln.split("\t")
            if len(cols) != 3:
                continue
            adds, dels, rel = cols
            c["files"] += 1
            # binary files report "-" for both counts
            lines = ((int(adds) if adds.isdigit() else 0)
                     + (int(dels) if dels.isdigit() else 0))
            c["adds"] += int(adds) if adds.isdigit() else 0
            c["dels"] += int(dels) if dels.isdigit() else 0
            top = rel.split("/")[0] + "/" if "/" in rel else "(root)"
            c["dirs"][top] = c["dirs"].get(top, 0) + lines
        out.append(c)
    return out


def _git_daily(path: str, days: int = 30) -> list[dict]:
    """Commit count per day over the trailing window, for the activity strip."""
    if not (path and Path(path, ".git").is_dir()):
        return []
    try:
        r = subprocess.run(["git", "-C", path, "log", f"--since={days}.days",
                            "--pretty=%cs"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        if r.returncode != 0:
            return []
    except Exception:
        return []
    counts: dict[str, int] = {}
    for ln in r.stdout.splitlines():
        day = ln.strip()
        if day:
            counts[day] = counts.get(day, 0) + 1
    return [{"day": d, "n": counts[d]} for d in sorted(counts)]


def _git_dirty(path: str, cap: int = 60) -> dict:
    """Uncommitted work summary from ``git status --porcelain``."""
    empty = {"total": 0, "staged": 0, "modified": 0, "untracked": 0, "files": []}
    if not (path and Path(path, ".git").is_dir()):
        return empty
    try:
        r = subprocess.run(["git", "-C", path, "status", "--porcelain"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        if r.returncode != 0:
            return empty
    except Exception:
        return empty
    files: list[dict] = []
    staged = modified = untracked = 0
    for ln in r.stdout.splitlines():
        if len(ln) < 4:
            continue
        x, y, rel = ln[0], ln[1], ln[3:].strip().strip('"')
        if x == "?" and y == "?":
            untracked += 1
            state = "untracked"
        elif x != " ":
            staged += 1
            state = "staged"
        else:
            modified += 1
            state = "modified"
        files.append({"path": rel, "state": state})
    return {"total": len(files), "staged": staged, "modified": modified,
            "untracked": untracked, "files": files[:cap]}


# --------------------------------------------------------------------------- #
# context (what the hub feeds this project)
# --------------------------------------------------------------------------- #
def _split_sections(payload: str) -> list[dict]:
    sections: list[dict] = []
    cur = {"title": "(preamble)", "lines": 0}
    body_lines = 0
    for ln in payload.splitlines():
        if ln.startswith("#"):
            if cur["lines"]:
                sections.append(cur)
            cur = {"title": ln.lstrip("#").strip() or "(untitled)", "lines": 0}
        else:
            cur["lines"] += 1 if ln.strip() else 0
        body_lines += 1
    if cur["lines"]:
        sections.append(cur)
    return sections


def _context_view(project_id: str, path: Optional[str]) -> dict:
    composed = compose(project_id, context_dir(_HUB))
    synced = {"in_project": False, "project_version": None, "up_to_date": None}
    if path:
        vfile = Path(path) / ".aimli" / "version.json"
        if vfile.exists():
            try:
                data = json.loads(vfile.read_text(encoding="utf-8"))
                pv = data.get("version")
                synced = {"in_project": True, "project_version": pv,
                          "up_to_date": pv == composed.version}
            except (ValueError, OSError):
                pass
    preview = composed.payload[:1400]
    return {
        "version": composed.version,
        "parts": list(composed.parts),
        "chars": len(composed.payload),
        "lines": composed.payload.count("\n") + (1 if composed.payload else 0),
        "sections": _split_sections(composed.payload),
        "preview": preview,
        "truncated": len(composed.payload) > len(preview),
        "synced": synced,
    }


# --------------------------------------------------------------------------- #
# fingerprint (the agent profile, from this project's real events)
# --------------------------------------------------------------------------- #
def _recent_activity(project_id: str, n: int = 12) -> list[dict]:
    if not _ACTIVITY.exists():
        return []
    out = []
    for ln in _ACTIVITY.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if rec.get("project") == project_id:
            out.append(rec)
    return out[-n:]


def _fingerprint(project_id: str, events: list[dict]) -> dict:
    ev = [e for e in events if e.get("project") == project_id]
    model_calls = [e for e in ev if e["name"] == "model_call"]
    post_gates = [e for e in ev if e["name"] == "post_gate"]
    escalations = [e for e in ev if e["name"] == "escalated"]
    blocks = [e for e in ev if e["name"] in ("blocked_post", "blocked_pre", "model_error")]
    shipped = any(e["name"] == "shipped" for e in ev)

    models: dict[str, int] = {}
    for e in model_calls:
        m = e.get("model")
        if m:
            models[m] = models.get(m, 0) + 1

    confs = [e["payload"].get("confidence") for e in post_gates
             if e["payload"].get("confidence") is not None]
    avg_conf = round(sum(confs) / len(confs), 3) if confs else None
    passed = sum(1 for e in post_gates if e["payload"].get("passed"))
    pass_rate = round(passed / len(post_gates), 3) if post_gates else None
    esc_rate = round(len(escalations) / len(model_calls), 3) if model_calls else 0.0
    in_tok = sum(e["payload"].get("in_tok", 0) or 0 for e in post_gates)
    out_tok = sum(e["payload"].get("out_tok", 0) or 0 for e in post_gates)

    # radar dimensions, each normalized to 0..1 (caps chosen for a readable shape)
    ctx_chars = len(compose(project_id, context_dir(_HUB)).payload)
    dims = {
        "throughput": min(1.0, len(ev) / 14.0),
        "gate rigor": (pass_rate if pass_rate is not None else 0.0),
        "confidence": (avg_conf if avg_conf is not None else 0.0),
        "autonomy": 1.0 if shipped else (0.25 if blocks else 0.5),
        "escalation": min(1.0, esc_rate * 2.0),
        "context": min(1.0, ctx_chars / 6000.0),
    }
    outcome = "shipped" if shipped else ("blocked" if blocks else "incomplete")
    return {
        "dims": dims,
        "models": [{"id": k, "calls": v} for k, v in sorted(models.items(),
                                                            key=lambda kv: -kv[1])],
        "model_calls": len(model_calls),
        "escalations": len(escalations),
        "blocks": len(blocks),
        "avg_confidence": avg_conf,
        "gate_pass_rate": pass_rate,
        "tokens": {"in": in_tok, "out": out_tok},
        "outcome": outcome,
        "events": len(ev),
        "activity": _recent_activity(project_id),
    }


# --------------------------------------------------------------------------- #
# scope & health (the two gauges on the project page)
# --------------------------------------------------------------------------- #
def _health(roadmap: dict, fingerprint: dict, uses: Optional[int]) -> dict:
    """A 0..100 composite of how *healthy* a project is, robust to missing signals.

    Three sub-scores, each 0..1; whichever are knowable are averaged (an unknown
    one is dropped, not counted as zero) so a project with no OMLi telemetry is
    judged on plan + freshness alone rather than punished for never having run:

      * progress  — plan momentum from the roadmap: (done + ½·doing − blocked)/total.
                    Distinct from raw completion %: in-progress counts, blocked hurts.
      * freshness — 30-day activity (commits / file mods), saturating at ~20.
      * delivery  — only when real run events exist: the run outcome, tempered by
                    gate-pass rate and average confidence when those are present.

    Returns score=None / label="unscoped" when nothing is knowable (no roadmap,
    no activity, no events) — the gauge then renders greyed.
    """
    parts: dict[str, float] = {}

    st = roadmap.get("stats", {})
    total = st.get("total", 0)
    if total:
        done, doing, blocked = st.get("done", 0), st.get("doing", 0), st.get("blocked", 0)
        parts["progress"] = max(0.0, min(1.0, (done + 0.5 * doing - blocked) / total))

    if uses is not None:
        parts["freshness"] = max(0.0, min(1.0, uses / 20.0))

    if fingerprint.get("events", 0):
        base = {"shipped": 1.0, "incomplete": 0.5, "blocked": 0.15}.get(
            fingerprint.get("outcome"), 0.5)
        extra = [v for v in (fingerprint.get("gate_pass_rate"),
                             fingerprint.get("avg_confidence")) if v is not None]
        parts["delivery"] = (base + sum(extra)) / (1 + len(extra))

    if not parts:
        return {"score": None, "label": "unscoped", "parts": {}}
    score = round(100 * sum(parts.values()) / len(parts))
    label = ("thriving" if score >= 75 else "steady" if score >= 50
             else "at risk" if score >= 30 else "stalled")
    return {"score": score, "label": label,
            "parts": {k: round(v, 3) for k, v in parts.items()}}


def families_with_health(refresh: bool = False) -> list[dict]:
    """build_family_metrics() enriched with each project's completion + health.

    Drives the Mind floor: every family node carries a `health` band and a
    `completion` %, computed from the same roadmap + run-event signals the
    drill-down page uses, so the floor and the details page never disagree.
    """
    events = _events(refresh)
    out: list[dict] = []
    for fam in build_family_metrics(refresh=refresh):
        pid = fam.get("id")
        roadmap = load_roadmap(pid, fam.get("path"), _HUB)
        fp = _fingerprint(pid, events)
        enriched = dict(fam)
        enriched["scoped"] = roadmap.get("source") != "none"
        enriched["completion"] = roadmap.get("stats", {}).get("pct", 0)
        enriched["health"] = _health(roadmap, fp, fam.get("uses"))
        icon = _registry_icon(pid) or _platform_meta(pid).get("icon")
        if icon and icon != "📦":
            enriched["icon"] = icon
        out.append(enriched)
    return out


def fleet_cicd() -> list[dict]:
    """Every registered project's real CI/CD pipeline, for the fleet overview graphic.

    One entry per known project (from the same registry the floor uses), each carrying
    the full :func:`scan_cicd` result. Projects with a live pipeline are surfaced first;
    within each group, the ones with more configured stages lead.
    """
    out: list[dict] = []
    for fam in build_family_metrics():
        pid = fam.get("id")
        if not pid:
            continue
        meta = _platform_meta(pid)
        path = fam.get("path")
        out.append({
            "id": pid, "label": meta["label"], "icon": meta["icon"],
            "role": meta["role"], "path": path,
            "exists": bool(fam.get("exists")), "cicd": scan_cicd(path),
        })
    out.sort(key=lambda p: (
        0 if p["cicd"].get("status") == "active" else 1,
        -len(p["cicd"].get("stages", [])),
        p["label"].lower(),
    ))
    return out


# --------------------------------------------------------------------------- #
# plan inputs (the latest assessment + the hub's lessons), traced from real state
# --------------------------------------------------------------------------- #
def _assessment_text_of(payload: dict) -> str:
    """Best-effort free text from a WorkResult payload (the assessment to mine for risk)."""
    if not isinstance(payload, dict):
        return ""
    for key in ("assessment", "risk", "summary", "text", "analysis", "result", "output"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return v
    parts = [v for k, v in payload.items()
             if isinstance(v, str) and v.strip() and k != "project"]
    return " ".join(parts)[:2000]


def _latest_assessment_text(project_id: str) -> str:
    """The latest WorkResult text in the chain rooted at this project's CanonicalInput.

    Traces provenance forward (CanonicalInput -> successors -> WorkResult) in the append-
    only artifact store, picking the most recent WorkResult. Empty when there is no store
    (a fresh checkout gitignores var/) or the project has no work chain yet.
    """
    if not _ARTIFACTS.exists():
        return ""
    try:
        from omli.artifacts import ArtifactStore
        store = ArtifactStore.from_log(_ARTIFACTS)
    except Exception:
        return ""

    def _is_project(a) -> bool:
        # Artifact payloads are frozen to a read-only mappingproxy (not a dict), so match
        # on the Mapping interface, not `isinstance(..., dict)` — the latter is always False
        # for a stored artifact and would make this lookup return nothing.
        return hasattr(a.payload, "get") and a.payload.get("project") == project_id

    roots = [a for a in store.by_kind("CanonicalInput") if _is_project(a)]
    work: list = []
    seen: set[str] = set()
    frontier = [r.id for r in roots]
    while frontier:
        cur = frontier.pop()
        if cur in seen:
            continue
        seen.add(cur)
        for succ in store.successors(cur):
            if succ.kind == "WorkResult":
                work.append(succ)
            frontier.append(succ.id)
    if not work:  # fall back to any project-tagged WorkResult not reachable via a root
        work = [a for a in store.by_kind("WorkResult") if _is_project(a)]
    if not work:
        return ""
    latest = max(work, key=lambda a: a.created_at)
    return _assessment_text_of(dict(latest.payload))


def _md_lessons() -> list[dict]:
    """Generic generalization lessons parsed from the conversation LESSONS.md (project-less).

    These have no project, so select_lessons only surfaces them as a latest-overall
    fallback when a project has no lessons of its own.
    """
    if not _LESSONS_MD.exists():
        return []
    out: list[dict] = []
    cur: Optional[str] = None
    for ln in _LESSONS_MD.read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.startswith(("-", "*")) and ln.lstrip("-* ").strip():
            if cur:
                out.append(cur)
            cur = ln.lstrip("-* ").strip()
        elif cur is not None and ln.strip() and not ln.startswith("#"):
            cur += " " + ln.strip()  # fold a wrapped continuation line
        elif ln.startswith("#"):
            if cur:
                out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    lessons = []
    for text in out:
        clean = text.replace("**", "").replace("`", "").strip()
        if len(clean) > 8:
            lessons.append({"text": clean[:300], "project": "",
                            "category": "generalization", "tags": ["conversation"],
                            "created_at": ""})
    return lessons


def _load_lessons(project_id: str) -> list[dict]:
    """All hub lessons for plan ranking: the durable lessons log + LESSONS.md fallback."""
    lessons: list[dict] = []
    if _LESSONS.exists():
        try:
            from omli.agents.reflector import MemoryStore
            for l in MemoryStore(_LESSONS).all():
                lessons.append({"text": l.text, "project": l.project,
                                "category": l.category, "tags": list(l.tags),
                                "created_at": l.created_at})
        except Exception:
            pass
    lessons.extend(_md_lessons())
    return lessons


# --------------------------------------------------------------------------- #
# public
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# predefined-action exports (the project-page Quick-action buttons)
# --------------------------------------------------------------------------- #
# Top-level dependency/lock manifests, in the order we present them. We scan only
# the project root (not deep) so the export stays fast and relevant; each file is
# truncated so a giant lock file can't bloat the doc.
_DEP_MANIFESTS = [
    ("requirements.txt", "text"), ("requirements-dev.txt", "text"),
    ("pyproject.toml", "toml"), ("setup.cfg", "ini"), ("setup.py", "python"),
    ("Pipfile", "toml"), ("environment.yml", "yaml"), ("environment.yaml", "yaml"),
    ("package.json", "json"), ("go.mod", "text"), ("Cargo.toml", "toml"),
    ("Gemfile", "ruby"), ("pom.xml", "xml"), ("build.gradle", "groovy"),
]
_DEP_MAX_CHARS = 8000


def _collect_dependencies(path: Optional[str]) -> list[dict]:
    """Read each known dependency manifest present in the project root."""
    if not path:
        return []
    root = Path(path)
    out: list[dict] = []
    for name, lang in _DEP_MANIFESTS:
        f = root / name
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        truncated = len(text) > _DEP_MAX_CHARS
        out.append({"name": name, "lang": lang,
                    "text": text[:_DEP_MAX_CHARS], "truncated": truncated})
    return out


def _roadmap_markdown(roadmap: dict) -> str:
    src = roadmap.get("source", "none")
    sprints = roadmap.get("sprints") or []
    if not sprints:
        return f"_No roadmap (source: {src})._\n"
    mark = {"done": "x", "doing": "~", "blocked": "!", "todo": " "}
    lines = [f"_source: {src}_\n"]
    for sp in sprints:
        head = f"### {sp.get('name', 'Sprint')} · {sp.get('status', 'todo')}"
        lines.append(head)
        if sp.get("goal"):
            lines.append(f"> {sp['goal']}")
        for r in sp.get("requirements", []):
            box = mark.get(r.get("status", "todo"), " ")
            lines.append(f"- [{box}] {r.get('title', '')}  _({r.get('status', 'todo')})_")
        lines.append("")
    return "\n".join(lines)


def build_context_export(project_id: str) -> Optional[tuple[str, str]]:
    """The composed hub context this project receives, as a downloadable doc.

    Returns ``(filename, text)`` or None if the project is unknown to the hub.
    """
    if build_project_profile(project_id) is None:
        return None
    composed = compose(project_id, context_dir(_HUB))
    meta = _platform_meta(project_id)
    header = (f"<!-- OMLi context export · project: {project_id} · "
              f"version: {composed.version} · "
              f"sources: {', '.join(composed.parts) or '(none)'} -->\n\n"
              f"# {meta['label']} — hub context\n\n")
    return (f"{project_id}.context.md", header + composed.payload)


def build_specs_export(project_id: str) -> Optional[tuple[str, str]]:
    """Project specs (plan of record) + dependency manifests, as a downloadable doc.

    Returns ``(filename, text)`` or None if the project is unknown to the hub.
    """
    fam = _family(project_id)
    if fam is None and project_id not in (_load_cfg().get("platforms", {}) or {}):
        return None
    meta = _platform_meta(project_id)
    path = (fam or {}).get("path") or _fallback_path(project_id)
    roadmap = load_roadmap(project_id, path, _HUB)
    deps = _collect_dependencies(path)

    parts = [f"# {meta['label']} — specs & dependencies\n",
             f"- **id:** `{project_id}`",
             f"- **role:** {meta['role']}",
             f"- **path:** `{path or '(unknown)'}`",
             "",
             "## Plan of record\n",
             _roadmap_markdown(roadmap),
             "## Dependencies\n"]
    if deps:
        for d in deps:
            parts.append(f"### `{d['name']}`\n")
            parts.append(f"```{d['lang']}\n{d['text']}"
                         f"{chr(10) + '… (truncated)' if d['truncated'] else ''}\n```\n")
    else:
        parts.append("_No dependency manifests found in the project root._\n")
    return (f"{project_id}.specs.md", "\n".join(parts))


def build_project_profile(project_id: str, refresh: bool = False) -> Optional[dict]:
    """Assemble the full drill-down profile for one project, or None if unknown."""
    fam = _family(project_id)
    meta = _platform_meta(project_id)
    # A project the hub knows about either as an ingested family or a config platform.
    if fam is None and project_id not in (_load_cfg().get("platforms", {}) or {}):
        return None
    path = (fam or {}).get("path") or _fallback_path(project_id)

    events = _events(refresh)
    uses = (fam or {}).get("uses")
    roadmap = load_roadmap(project_id, path, _HUB)
    fingerprint = _fingerprint(project_id, events)
    from omli.viz.affinity import conversation_suggestions
    from omli.viz.suggest import build_suggestions
    context_view = _context_view(project_id, path)
    vcs = {"commits": _git_log(path) if path else [],
           "daily": _git_daily(path) if path else [],
           "dirty": _git_dirty(path) if path else
           {"total": 0, "staged": 0, "modified": 0, "untracked": 0, "files": []}}
    suggestions = build_suggestions(roadmap, context_view, vcs, fingerprint, project_id)
    # attach severity/time/risk scores so the scrum board can badge + sort the cards
    from omli.viz.triage import score as _triage_score
    for _s in suggestions:
        _s["scores"] = _triage_score(_s)
        _s["project"] = project_id
    conversations = conversation_suggestions(project_id)
    from omli.viz.planning import build_plan
    plan = build_plan(roadmap, vcs["commits"], _latest_assessment_text(project_id),
                      _load_lessons(project_id), project_id)
    return {
        "id": project_id,
        "label": meta["label"],
        "icon": meta["icon"],
        "role": meta["role"],
        "path": path,
        "exists": bool((fam or {}).get("exists")),
        "size_gb": (fam or {}).get("size_gb"),
        "uses": uses,
        "uses_source": (fam or {}).get("uses_source"),
        "scoped": roadmap.get("source") != "none",
        "completion": roadmap.get("stats", {}).get("pct", 0),
        "health": _health(roadmap, fingerprint, uses),
        "vcs": vcs,
        "cicd": scan_cicd(path),
        "roadmap": roadmap,
        "context": context_view,
        "fingerprint": fingerprint,
        "suggestions": suggestions,
        "conversations": conversations,
        "plan": plan,
    }
