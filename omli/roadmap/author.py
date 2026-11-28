"""RAG-assisted roadmap authoring — fill out a real proposal, not a skeleton.

`propose.py` can only scan checkbox markdown or emit a scoping skeleton. This
module adds the third path: ground a single model call in what the project's
repo actually says (TF-IDF `retrieve()` over README/docs, the scanned plan,
the existing plan-of-record, recent commit subjects), ask for a structured
sprint plan, then deterministically validate everything that comes back.

Primitive 2 sandwich, same shape as `omli.mindmap.roadmap.expand_branch`:
deterministic pre (clamped grounding) -> ONE injectable ``Generate`` call ->
deterministic post (strict JSON extraction, status vocabulary via the
canonical `_norm_state`, an EVIDENCE GATE, dedup, caps) -> fallback to the
scanned/skeleton proposal so the model is never the last decision-maker.

Evidence gate: the model may only mark a requirement `done`/`doing`/`blocked`
if a matching title already carries that status in the plan-of-record or the
repo scan. Everything unevidenced is coerced to `todo` — a proposal cannot
hallucinate progress.

DoD contract (the plan-program procedure, wired in 2026-07-09): every authored
requirement must carry a testable definition of done — ONE sentence starting
"Done when", naming an end state a test, query, or artifact-store walk can
verify. The post-gate enforces the shape deterministically; a requirement whose
DoD fails the contract survives WITHOUT the field (and is counted in
`_meta.dods_dropped`) rather than entering the plan with a vague promise.

Propose-only: output goes through `write_proposal` into
context/projects/proposals/; promotion into the plan-of-record stays human.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from omli.mindmap.retrieve import retrieve
from omli.models.errors import ModelError
from omli.roadmap.propose import build_proposal
from omli.roadmap.staleness import _git
from omli.viz.roadmap import _norm_state, _scan_markdown, _stats, load_roadmap

Generate = Callable[[str], str]

MAX_SPRINTS = 6
MAX_REQS_PER_SPRINT = 8
_EVIDENCED = {"done", "doing", "blocked"}

# DoD contract: "Done when <verifiable end state>". Deterministic shape checks —
# the gate can't judge testability, but it can refuse vague one-liners and
# title parroting, which are the observed failure modes.
_DOD_PREFIX = "done when"
_DOD_MIN_WORDS = 6
_DOD_MAX_CHARS = 300


# --------------------------------------------------------------------------- #
# deterministic pre: grounding
# --------------------------------------------------------------------------- #

def _norm_title(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(s).lower()))


def _known_statuses(existing: dict, scanned: dict) -> dict[str, str]:
    """title -> status map from the plan-of-record + repo scan (the evidence)."""
    known: dict[str, str] = {}
    for src in (scanned, existing):          # plan-of-record wins on conflict
        for sp in src.get("sprints") or []:
            for req in sp.get("requirements") or []:
                t = _norm_title(req.get("title", ""))
                if t:
                    known[t] = _norm_state(req.get("status"))
    return known


def _grounding(project: str, proj_dir: Path, existing: dict,
               scanned: dict, k: int) -> dict[str, Any]:
    snippets = retrieve(f"{project} roadmap plan goals architecture next steps",
                        k=k, root=proj_dir)
    commits = (_git(["log", "-15", "--format=%s"], proj_dir) or "").splitlines()

    def plan_lines(src: dict) -> list[str]:
        lines = []
        for sp in (src.get("sprints") or [])[:MAX_SPRINTS * 2]:
            lines.append(f"sprint [{_norm_state(sp.get('status'))}] {sp.get('name', '')}")
            for req in (sp.get("requirements") or [])[:MAX_REQS_PER_SPRINT]:
                lines.append(f"  - [{_norm_state(req.get('status'))}] {req.get('title', '')}")
        return lines

    return {
        "snippets": snippets,
        "commits": [c.strip()[:100] for c in commits if c.strip()][:15],
        "existing_plan": plan_lines(existing)[:80],
        "scanned_plan": plan_lines(scanned)[:80],
    }


def _build_prompt(project: str, g: dict[str, Any],
                  extra_grounding: Optional[Sequence[str]] = None,
                  extra_grounding_title: str = "ADDITIONAL GROUNDING",
                  directives: Optional[Sequence[str]] = None) -> str:
    context = "\n".join(
        f"- [{s['title']}] {s['snippet'][:300]}" for s in g["snippets"]
    ) or "- (no docs retrieved — plan only from the sections below)"
    existing = "\n".join(g["existing_plan"]) or "(none — this project has no plan-of-record yet)"
    scanned = "\n".join(g["scanned_plan"]) or "(none)"
    commits = "\n".join(f"- {c}" for c in g["commits"]) or "- (no git history readable)"
    extra = ""
    if extra_grounding:
        lines = "\n".join(str(x).strip()[:300] for x in extra_grounding if str(x).strip())
        if lines:
            extra = (f"{extra_grounding_title}:\n{lines}\n"
                     "Every entry above MUST appear as a requirement in the plan.\n\n")
    picked = ""
    if directives:
        lines = "\n".join(f"- {str(d).strip()[:300]}" for d in directives if str(d).strip())
        if lines:
            picked = ("HUMAN-SELECTED PARTICULARS (hard constraints from the "
                      f"reviewer — obey them):\n{lines}\n\n")
    return (
        "You are a roadmap author inside OMLi, a local-first AI platform. Draft a "
        f"realistic execution roadmap PROPOSAL for the project '{project}', grounded "
        "ONLY in the material below. A human will review it before it becomes the plan.\n\n"
        f"RETRIEVED PROJECT DOCS:\n{context}\n\n"
        f"CURRENT PLAN-OF-RECORD (refresh it; keep what is still right):\n{existing}\n\n"
        f"PLAN SCANNED FROM REPO MARKDOWN:\n{scanned}\n\n"
        f"RECENT COMMIT SUBJECTS (evidence of what is already built):\n{commits}\n\n"
        + extra + picked +
        "RULES:\n"
        f"- at most {MAX_SPRINTS} sprints, each with 2-{MAX_REQS_PER_SPRINT} requirements\n"
        "- order sprints by execution; every requirement is one verifiable deliverable,\n"
        "  verb-led, max 14 words\n"
        "- statuses come from: done, doing, todo, blocked\n"
        "- mark done/doing ONLY for work the material above proves exists; when unsure use todo\n"
        "- do not invent technology or integrations the material does not mention\n"
        '- every requirement carries "dod": ONE sentence starting exactly "Done when",\n'
        "  naming a concrete end state a test, query, file, or route can verify\n"
        '  (e.g. "Done when test_x.py passes with 5 assertions") — never "improve X"\n\n'
        "Reply with ONLY a JSON object:\n"
        '{"sprints": [{"name": str, "goal": str, "status": str,\n'
        '              "requirements": [{"title": str, "status": str, "dod": str}]}]}\n'
        "JSON:"
    )


# --------------------------------------------------------------------------- #
# deterministic post: extraction + validation + evidence gate
# --------------------------------------------------------------------------- #

def _extract_json_object(text: str) -> dict[str, Any]:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    raw = fenced.group(1) if fenced else None
    if raw is None:
        m = re.search(r"\{.*\}", text, re.S)
        raw = m.group(0) if m else None
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _valid_dod(raw: Any, title: str) -> str:
    """The DoD contract, deterministically: 'Done when …', long enough to name a
    real end state, and not just the title restated. Returns '' when it fails."""
    dod = " ".join(str(raw or "").split()).strip()[:_DOD_MAX_CHARS]
    if not dod.lower().startswith(_DOD_PREFIX):
        return ""
    if len(dod.split()) < _DOD_MIN_WORDS:
        return ""
    if _norm_title(dod.lower().removeprefix(_DOD_PREFIX)) == _norm_title(title):
        return ""
    return dod


def _gate_sprints(parsed: dict[str, Any],
                  known: dict[str, str]) -> tuple[list[dict], int, int]:
    """Validate model sprints; returns (sprints, n_coerced, n_dods_dropped).
    Empty sprints = rejected."""
    out: list[dict] = []
    seen_titles: set[str] = set()
    coerced = 0
    dods_dropped = 0
    raw = parsed.get("sprints")
    for sp in raw if isinstance(raw, list) else []:
        if not isinstance(sp, dict):
            continue
        name = " ".join(str(sp.get("name", "")).split()).strip()[:80]
        if not name:
            continue
        reqs = []
        for req in sp.get("requirements") if isinstance(sp.get("requirements"), list) else []:
            if not isinstance(req, dict):
                continue
            title = " ".join(str(req.get("title", "")).split()).strip()[:140]
            key = _norm_title(title)
            if not title or key in seen_titles:
                continue
            status = _norm_state(req.get("status"))
            # Evidence gate: progress must already exist in the plan or the scan.
            if status in _EVIDENCED and known.get(key) != status:
                status = "todo"
                coerced += 1
            seen_titles.add(key)
            item = {"title": title, "status": status}
            dod = _valid_dod(req.get("dod"), title)
            if dod:
                item["dod"] = dod
            elif req.get("dod") is not None:
                dods_dropped += 1
            reqs.append(item)
        if not reqs:
            continue
        sprint_status = _norm_state(sp.get("status"))
        if sprint_status in _EVIDENCED and not all(
                r["status"] == "done" for r in reqs):
            if sprint_status == "done":
                sprint_status = "doing" if any(
                    r["status"] in ("done", "doing") for r in reqs) else "todo"
                coerced += 1
        out.append({
            "name": name,
            "status": sprint_status,
            "goal": " ".join(str(sp.get("goal", "")).split()).strip()[:300],
            "requirements": reqs[:MAX_REQS_PER_SPRINT],
        })
        if len(out) >= MAX_SPRINTS:
            break
    return out, coerced, dods_dropped


# A plan is a SHELL (still authorable) below these bars; DEVELOPED at/above them.
# Deliberately conservative: refusing to author costs one --force; overwriting a
# curated program with a flatter model draft costs real planning work (learned on a
# client-vertical repo 2026-07-08 — the model flattened an 11-sprint program to 5
# generic sprints even with the plan in its grounding).
_SHELL_MAX_REQS = 5          # tiny plans with no other curation signals
_SKELETON_MARKERS = (        # the literal scoping skeleton, wherever it came from
    "scope this project",
    "define the first sprint's goal",
    "list the requirements that satisfy it",
)


def assess_plan_of_record(project: str, proj_dir: Optional[str | Path],
                          hub: Optional[Path] = None) -> dict[str, Any]:
    """Deterministically grade the hub plan-of-record: none | shell | developed.

    Authoring is a tool for UNPLANNED (or barely-planned) projects. Curation
    signals that mark a plan as developed: several sprints, stated sprint
    goals, and statuses that track reality (anything beyond all-todo). The
    scoping skeleton and tiny goal-less all-todo plans stay authorable.

    Returns {"level", "reason", "sprints", "requirements", "goals",
    "non_todo"} so callers can explain the verdict.
    """
    existing = load_roadmap(project, proj_dir, hub)
    if existing.get("source") != "yaml" or not existing.get("sprints"):
        return {"level": "none", "reason": "no plan-of-record YAML in the hub",
                "sprints": 0, "requirements": 0, "goals": 0, "non_todo": 0}

    sprints = existing["sprints"]
    reqs = [r for sp in sprints for r in (sp.get("requirements") or [])]
    goals = sum(1 for sp in sprints if str(sp.get("goal", "")).strip())
    non_todo = sum(1 for r in reqs if _norm_state(r.get("status")) != "todo") + \
        sum(1 for sp in sprints if _norm_state(sp.get("status")) != "todo")
    stats = {"sprints": len(sprints), "requirements": len(reqs),
             "goals": goals, "non_todo": non_todo}

    text = " ".join(
        [str(sp.get("name", "")) for sp in sprints]
        + [str(r.get("title", "")) for r in reqs]).lower()
    if any(m in text for m in _SKELETON_MARKERS):
        return {"level": "shell",
                "reason": "plan is the scoping skeleton", **stats}
    if len(reqs) <= _SHELL_MAX_REQS and goals == 0 and non_todo == 0:
        return {"level": "shell",
                "reason": f"tiny plan ({len(reqs)} req(s)) with no goals and "
                          "no status tracking", **stats}
    return {"level": "developed",
            "reason": f"{len(sprints)} sprint(s) / {len(reqs)} req(s), "
                      f"{goals} goal(s), {non_todo} status(es) beyond todo", **stats}


def plan_of_record_exists(project: str, proj_dir: Optional[str | Path],
                          hub: Optional[Path] = None) -> bool:
    """Back-compat: True only for a DEVELOPED plan-of-record (shells stay authorable)."""
    return assess_plan_of_record(project, proj_dir, hub)["level"] == "developed"


# --------------------------------------------------------------------------- #
# the authoring call
# --------------------------------------------------------------------------- #

def author_proposal(project: str, proj_dir: Optional[str | Path],
                    hub: Optional[Path] = None, *,
                    generate: Optional[Generate] = None,
                    engine_label: str = "unspecified",
                    k: int = 6,
                    now: Optional[datetime] = None,
                    extra_grounding: Optional[Sequence[str]] = None,
                    extra_grounding_title: str = "ADDITIONAL GROUNDING",
                    directives: Optional[Sequence[str]] = None) -> dict:
    """Build a RAG-grounded roadmap proposal dict, ready for `write_proposal`.

    Falls back to `build_proposal` (scanned/skeleton) whenever the model path is
    unavailable or its output fails the post-gate; `_meta.generated_from` says
    which path produced the result, and `_meta.author_fallback` says why when
    the model path did not. `extra_grounding` adds one caller-titled section of
    must-plan lines to the prompt (e.g. backlog items); the caller enforces
    their presence with its own post-gate.
    """
    now = now or datetime.now(timezone.utc)
    baseline = build_proposal(project, proj_dir, hub, now=now)
    if generate is None:
        baseline["_meta"]["author_fallback"] = "no generate callable (model unavailable)"
        return baseline
    if not (proj_dir and Path(proj_dir).is_dir()):
        baseline["_meta"]["author_fallback"] = "project directory unavailable"
        return baseline

    proj_dir = Path(proj_dir)
    existing = load_roadmap(project, proj_dir, hub)
    scanned = _scan_markdown(proj_dir)
    known = _known_statuses(existing, scanned)
    grounding = _grounding(project, proj_dir, existing, scanned, k)

    try:
        completion = generate(_build_prompt(project, grounding, extra_grounding,
                                            extra_grounding_title, directives))
        sprints, coerced, dods_dropped = _gate_sprints(
            _extract_json_object(completion), known)
    except ModelError as exc:
        baseline["_meta"]["author_fallback"] = f"model error: {exc}"
        return baseline
    except Exception as exc:  # a copilot feature must never crash the CLI
        baseline["_meta"]["author_fallback"] = f"{type(exc).__name__}: {exc}"
        return baseline

    if not sprints:
        baseline["_meta"]["author_fallback"] = "model output failed the post-gate"
        return baseline

    return {
        "project": project,
        "sprints": sprints,
        "_meta": {
            "kind": "roadmap-proposal",
            "generated_at": now.isoformat(),
            "generated_from": "rag-claude",
            "engine": engine_label,
            "replaces_existing": existing.get("source") == "yaml",
            "proposed_stats": _stats(sprints),
            "grounding_sources": sorted({s["title"] for s in grounding["snippets"]})[:12],
            "statuses_coerced_by_evidence_gate": coerced,
            "dod_contract": "done-when-v1",
            "dods_dropped": dods_dropped,
        },
    }
