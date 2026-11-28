"""Reconcile a project's roadmap against what its repo actually delivered — hybrid gate.

The staleness wake (``omli.roadmap.wake``) only asks *"has the plan drifted?"* and, if so,
regenerates a scaffold proposal. It never decides *which specific requirements are done* —
that judgement has been left to a human, so delivered work sits in the plan as ``todo`` /
``doing`` until someone hand-flips it. This module closes that loop deterministically.

For every open (``todo`` / ``doing``) requirement it reads the concrete artifacts named in
the title — file paths (``core/feature_bridge.py``), branch names (``feat/…``) — and grounds
them in the project's git history. Nothing is inferred from prose: a requirement with no
artifact token (e.g. "trustworthy metrics") yields no evidence and is left untouched.

That leaves a large blind spot, because most requirements are prose. A requirement may
therefore also carry an explicit ``ref:`` (typically the backlog id it was promoted from),
which the commit that delivers it asserts with a trailer::

    Roadmap: <project>/<ref>

That trailer is the only evidence source that is **repo-agnostic**: it is searched in the
project's own repo *and* in the hub, because on this platform a project's deliverable often
lands in the hub (a project's engine may live under ``omli/``, and other projects
can delegate emission the same way). Path and branch evidence stay strictly project-scoped —
a file of the same name in another repo must never satisfy a requirement.

Confidence is **hybrid** (Primitive 2 — a gate, not a guess):

  * **high**  → auto-applied to the plan-of-record. A delivery trailer naming the
                requirement's ref (an explicit human assertion, in an immutable commit);
                or a named branch is merged (the landing *is* the deliverable); or a named
                file is committed *and* its branch is merged. Conclusive; only ever flips
                ``todo``/``doing`` → ``done``.
  * **medium** → written to a review proposal, never applied. A named file is committed but
                no merged-branch signal corroborates it.
  * **none**  → skipped (no artifact token and no ref, or contradictory / absent evidence).

Auto-apply is the narrowest possible mutation of the plan-of-record: it marks hard-evidenced
completion and nothing else — it never adds, removes, downgrades, or rescopes a requirement.
Everything below ``high`` stays propose-only, preserving the human gate where judgement is
still needed. Formatting and comments in the roadmap YAML are preserved (line-level edits,
not a re-serialize).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import yaml

from omli.beacon import beat
from omli.roadmap.collect import registered_projects
from omli.roadmap.propose import proposal_dir
from omli.roadmap.staleness import _git, _is_git_repo
from omli.viz.roadmap import roadmap_path

# Repo root, so the durable learning signal lands in the same var/ store the Reflector uses.
_REPO = Path(__file__).resolve().parents[2]

# Artifact tokens we can ground in git. A path must end in a known source extension so a
# version string ("0.1.0") or a bare ratio isn't mistaken for a file.
_PATH_RE = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_./-]*\."
    r"(?:py|ya?ml|json|md|txt|csv|tsv|ipynb|toml|cfg|ini|sh|ps1|js|jsx|ts|tsx|sql|parquet)\b",
    re.IGNORECASE,
)
_BRANCH_RE = re.compile(
    r"(?:feat|fix|refactor|chore|docs|test|ci|build|perf|style|hotfix|release)/[A-Za-z0-9._/-]+"
)

_OPEN_STATES = ("todo", "doing")

# Verbs that act on a pre-existing artifact: for these, a named file merely *existing* in
# history is no evidence the change landed, so file-only (medium) evidence is not trusted.
# (High confidence still stands — a merged branch is a real completion event.)
_MODIFY_VERB_RE = re.compile(
    r"\b(fix|extend|improve|refactor|remove|delete|update|migrate|harden|"
    r"optimi[sz]e|rework|debug|patch|tweak|adjust|clean\s?up)\b", re.IGNORECASE)


@dataclass
class Finding:
    index: int          # global requirement ordinal (document order), for the line flipper
    sprint: str
    title: str
    status: str         # current status (todo | doing)
    confidence: str     # high | medium
    paths: list[str] = field(default_factory=list)
    branches: list[str] = field(default_factory=list)
    ref: str = ""       # the requirement's delivery ref, when a trailer asserted it
    note: str = ""


# --------------------------------------------------------------------------- #
# Pure evidence extraction + scoring (unit-tested without git).
# --------------------------------------------------------------------------- #

def extract_tokens(title: str) -> dict[str, list[str]]:
    """Pull the file-path and branch-name artifacts a requirement title names."""
    paths = list(dict.fromkeys(_PATH_RE.findall(title or "")))
    branches = list(dict.fromkeys(_BRANCH_RE.findall(title or "")))
    # A branch like feat/x.py would also match the path regex — keep it a branch only.
    paths = [p for p in paths if not any(p in b for b in branches)]
    return {"paths": paths, "branches": branches}


def classify(*, has_path: bool, path_delivered: bool,
             has_branch: bool, branch_merged: bool,
             ref_asserted: bool = False) -> Optional[str]:
    """Hybrid confidence from grounded evidence. Pure; git lives in the callers.

    high   : a delivery trailer asserted this requirement's ref; OR a merged branch
             corroborated by a delivered file; OR a merged branch that is itself the
             deliverable (no file named).
    medium : a delivered file with no merged-branch corroboration.
    none   : no usable evidence (or a named file that never landed).

    The trailer outranks everything: unlike a path or a branch name — which are inferred
    from the requirement's prose and could coincide — it is a deliberate statement, made by
    whoever landed the change, that this specific requirement is what the commit delivered.
    """
    if ref_asserted:
        return "high"
    if branch_merged and (path_delivered or not has_path):
        return "high"
    if path_delivered:
        return "medium"
    return None


# --------------------------------------------------------------------------- #
# Git-grounded evidence.
# --------------------------------------------------------------------------- #

def _path_delivered(proj_dir: str | Path, path: str) -> bool:
    """True if ``path`` has any commit in the project's history (it was really added)."""
    out = _git(["log", "-1", "--format=%H", "--", path], proj_dir)
    return bool(out)


def trailer_for(project: str, ref: str) -> str:
    """The exact commit-trailer text that asserts delivery of one requirement.

    Project-namespaced so the same ref can never be claimed across projects.
    """
    return f"Roadmap: {project}/{ref}"


def _search_dirs(proj_dir: Optional[str | Path]) -> list[str]:
    """Where a delivery trailer may live: the project's repo, and the hub.

    Trailer evidence is deliberately repo-agnostic — a project's deliverable frequently
    lands in the hub rather than in its own tree, and some projects (data-only ones) are not
    git repos at all. Both are de-duplicated and each is checked for being a real repo.
    """
    out: list[str] = []
    for cand in (proj_dir, _REPO):
        if not cand:
            continue
        s = str(Path(cand))
        if s not in out and _is_git_repo(s):
            out.append(s)
    return out


def _ref_delivered(search_dirs: list[str], project: str, ref: str) -> bool:
    """True if any commit in any searched repo carries this requirement's delivery trailer."""
    if not ref:
        return False
    trailer = trailer_for(project, ref)
    for d in search_dirs:
        # -F: the trailer is matched as a fixed string, so a ref containing regex
        # metacharacters can never widen the search.
        if _git(["log", "--all", "-F", "--grep", trailer, "--format=%H", "-1"], d):
            return True
    return False


def _branch_merged(proj_dir: str | Path, branch: str) -> bool:
    """True if ``branch`` has landed — merged into a current ref, or named by a merge commit.

    Covers both a still-present merged branch and one deleted after merge (its name survives
    in the "Merge … from …/<branch>" commit subject).
    """
    merged = _git(["branch", "--merged"], proj_dir)
    if merged:
        names = {ln.lstrip("*+ ").strip() for ln in merged.splitlines()}
        if branch in names or branch.split("/")[-1] in names:
            return True
    hit = _git(["log", "--merges", "-F", "--grep", branch, "--oneline", "-1", "--all"], proj_dir)
    return bool(hit)


# --------------------------------------------------------------------------- #
# Gather findings for one project.
# --------------------------------------------------------------------------- #

def gather(project: str, proj_dir: Optional[str | Path],
           hub: Optional[Path] = None) -> list[Finding]:
    """Every open requirement with usable delivery evidence, scored high/medium.

    No git call is made for a requirement that names no artifact and carries no ref — fuzzy
    items cost nothing and are simply never reconciled here.
    """
    rp = roadmap_path(project, hub)
    if not rp.exists():
        return []
    # Trailer evidence can live in the hub, so a project whose own directory is not a git
    # repo (a data-only project) is still reconcilable. Path/branch evidence, however, stays
    # scoped to the project's own repo.
    search_dirs = _search_dirs(proj_dir)
    if not search_dirs:
        return []
    own_repo = proj_dir if (proj_dir and _is_git_repo(proj_dir)) else None
    try:
        data = yaml.safe_load(rp.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return []

    findings: list[Finding] = []
    idx = -1
    for sprint in data.get("sprints", []) or []:
        sname = str(sprint.get("name", ""))
        for req in sprint.get("requirements", []) or []:
            idx += 1
            if not isinstance(req, dict):
                continue
            status = str(req.get("status", "")).strip().lower()
            if status not in _OPEN_STATES:
                continue
            title = str(req.get("title", ""))
            ref = str(req.get("ref", "") or "").strip()
            tok = extract_tokens(title)
            if not tok["paths"] and not tok["branches"] and not ref:
                continue  # nothing to ground — no git work, never reconciled
            asserted = _ref_delivered(search_dirs, project, ref)
            delivered = [p for p in tok["paths"] if own_repo and _path_delivered(own_repo, p)]
            merged = [b for b in tok["branches"] if own_repo and _branch_merged(own_repo, b)]
            conf = classify(has_path=bool(tok["paths"]), path_delivered=bool(delivered),
                            has_branch=bool(tok["branches"]), branch_merged=bool(merged),
                            ref_asserted=asserted)
            if conf is None:
                continue
            if conf == "medium" and _MODIFY_VERB_RE.search(title):
                continue  # "fix/extend <file>": the file pre-existing proves nothing landed
            note = "delivery trailer" if asserted else (
                ("merged branch" if merged else "")
                + (" + committed file" if merged and delivered else
                   ("committed file" if delivered and not merged else "")))
            findings.append(Finding(index=idx, sprint=sname, title=title, status=status,
                                    confidence=conf, paths=delivered, branches=merged,
                                    ref=(ref if asserted else ""), note=note.strip(" +")))
    return findings


# --------------------------------------------------------------------------- #
# Apply (high) — line-level flip that preserves comments + formatting.
# --------------------------------------------------------------------------- #

# A requirement is written either block-style, over several lines:
#     - title: something
#       status: todo
# or as a one-line flow map (the style 12 of the roadmaps use):
#     - { title: "something", status: todo }
# Both must be reachable, at any indent — a roadmap the flipper cannot edit silently
# downgrades every high-confidence finding in that project to propose-only.
_TITLE_RE = re.compile(r"^(\s*)-\s+title:")             # block-style requirement item
_INLINE_RE = re.compile(r"^(\s*)-\s*\{(?=.*\btitle\s*:)")  # flow-map requirement item
_REQ_STATUS_RE = re.compile(r"^(\s*)(status:\s*)(todo|doing)(\s*)$")   # its status line
_INLINE_STATUS_RE = re.compile(r"(\bstatus\s*:\s*)(todo|doing)\b")     # ...inline
_INDENT_RE = re.compile(r"^(\s*)")


def set_requirement_statuses(path: str | Path, indices: set[int],
                             new_status: str = "done") -> int:
    """Flip the status of the requirements at ``indices`` (global order) to ``new_status``.

    Line-oriented so YAML comments, key order, and folded multi-line titles are untouched.
    Only ``todo``/``doing`` REQUIREMENT statuses are ever changed. A sprint's own status is
    protected structurally: for block style the status line must be indented deeper than the
    requirement's ``-`` marker, and the arm is dropped as soon as a line dedents back to the
    marker's level or beyond — so the flipper can never walk out of a requirement and into
    the next sprint's header.
    """
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    req_idx = -1
    armed = False
    marker_indent = 0
    flipped = 0
    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        eol = line[len(stripped):] or "\n"

        inline = _INLINE_RE.match(stripped)
        if inline:
            req_idx += 1
            armed = False                     # a flow map is self-contained
            if req_idx in indices:
                new_line, n = _INLINE_STATUS_RE.subn(
                    lambda m: f"{m.group(1)}{new_status}", stripped, count=1)
                if n:
                    lines[i] = new_line + eol
                    flipped += 1
            continue

        block = _TITLE_RE.match(stripped)
        if block:
            req_idx += 1
            armed = req_idx in indices
            marker_indent = len(block.group(1))
            continue

        if armed:
            if stripped.strip() and len(_INDENT_RE.match(stripped).group(1)) <= marker_indent:
                armed = False                 # dedented out of the requirement — stop looking
                continue
            m = _REQ_STATUS_RE.match(stripped)
            if m and len(m.group(1)) > marker_indent:
                lines[i] = f"{m.group(1)}{m.group(2)}{new_status}{m.group(4)}{eol}"
                flipped += 1
                armed = False
    if flipped:
        p.write_text("".join(lines), encoding="utf-8")
    return flipped


# --------------------------------------------------------------------------- #
# Propose (medium) — never touches the plan-of-record.
# --------------------------------------------------------------------------- #

def reconcile_proposal_path(project: str, hub: Optional[Path] = None) -> Path:
    return proposal_dir(hub) / f"{project}.reconcile.proposed.yaml"


def write_reconcile_proposal(project: str, medium: list[Finding],
                             hub: Optional[Path] = None,
                             *, now: Optional[datetime] = None) -> Path:
    """Write the medium-confidence candidates to a review proposal (not auto-applied)."""
    now = now or datetime.now(timezone.utc)
    path = reconcile_proposal_path(project, hub)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "project": project,
        "kind": "roadmap-reconcile-proposal",
        "generated_at": now.isoformat(),
        "candidates": [
            {"sprint": f.sprint, "title": f.title, "current_status": f.status,
             "proposed_status": "done",
             "evidence": {"paths": f.paths, "branches": f.branches,
                          "ref": f.ref, "note": f.note}}
            for f in medium
        ],
    }
    header = (
        f"# PROPOSED status reconciliation for {project} — NOT auto-applied.\n"
        f"# Each candidate shows partial delivery evidence; review, then flip it in\n"
        f"# context/projects/{project}.roadmap.yaml.\n"
    )
    path.write_text(header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
                    encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Durable learning signal — recurring drift becomes a reviewable lesson.
# --------------------------------------------------------------------------- #

def record_drift_lesson(project: str, applied: list[Finding], proposed_n: int) -> None:
    """File an (unapproved) lesson when real drift was corrected, for long-term learning.

    A reconciled requirement means completion wasn't recorded when the work actually landed.
    Writing that as a Reflector lesson routes it into the same review-and-adopt pipeline the
    retrospective engine feeds, so a project that *keeps* drifting produces a standing signal
    the system can learn from (e.g. enforce a status flip at merge) — not a silent re-fix each
    session. Idempotent (skips if an identical lesson already exists) and best-effort.
    """
    if not applied:
        return
    try:
        from omli.agents.reflector import Lesson, MemoryStore
        from omli.emergence.engine import LESSONS_LOG

        sprints = sorted({f.sprint for f in applied if f.sprint})
        titles = "; ".join(f.title[:60] for f in applied[:4])
        more = f" (+{len(applied) - 4} more)" if len(applied) > 4 else ""
        text = (
            f"Roadmap drift in {project}: {len(applied)} delivered requirement(s) were "
            f"auto-reconciled to done from git evidence — completion was not recorded when "
            f"the work landed. Close the loop at delivery (flip roadmap status on the "
            f"merge/commit that satisfies a requirement) so the plan-of-record stays "
            f"trustworthy without after-the-fact reconciliation. Reconciled: {titles}{more}."
        )
        store = MemoryStore(_REPO / LESSONS_LOG)
        if store.has_text(text):
            return
        store.append(Lesson(
            text=text, source_artifact_ids=(),
            project=project, sprint=(sprints[0] if sprints else ""),
            category="process/roadmap-drift",
            tags=("roadmap", "reconcile", "drift", project),
        ))
    except Exception:  # noqa: BLE001 - learning is a bonus; it must never break reconcile
        return


# --------------------------------------------------------------------------- #
# Run one project / the whole registry.
# --------------------------------------------------------------------------- #

def run_project(project: str, proj_dir: Optional[str | Path],
                hub: Optional[Path] = None, *, apply_high: bool = True) -> dict:
    """Reconcile one project: auto-apply high-confidence flips, propose the medium ones."""
    findings = gather(project, proj_dir, hub)
    high = [f for f in findings if f.confidence == "high"]
    medium = [f for f in findings if f.confidence == "medium"]

    applied = 0
    propose = list(medium)
    if apply_high and high:
        applied = set_requirement_statuses(roadmap_path(project, hub),
                                           {f.index for f in high})
        # Any high-confidence item that didn't flip (e.g. already done) still gets reviewed.
        if applied < len(high):
            propose = high[applied:] + propose
    elif not apply_high:
        # propose-only: nothing is auto-applied, so high joins the review set too.
        propose = high + propose

    proposal = None
    if propose:
        proposal = str(write_reconcile_proposal(project, propose, hub))

    if applied:
        # Durable learning signal (the user's requirement): recurring drift is reviewable,
        # not just silently re-fixed. Only the auto-applied (high-confidence) set is asserted.
        record_drift_lesson(project, high[:applied], len(propose))

    if applied or propose:
        beat(project, "roadmap-reconcile", "done",
             detail=f"{applied} auto-flipped, {len(propose)} proposed",
             applied=applied, proposed=len(propose))
    return {
        "project": project,
        "applied": applied,
        "applied_titles": [f.title for f in high][:applied] if applied else [],
        "proposed": len(propose),
        "proposal_path": proposal,
    }


def run_due(hub: Optional[Path] = None, *,
            projects: Optional[list[dict]] = None,
            apply_high: bool = True) -> list[dict]:
    """Reconcile every registered project. Never raises for one — a bad repo can't abort it."""
    results: list[dict] = []
    for proj in (projects if projects is not None else registered_projects(hub)):
        try:
            r = run_project(proj["id"], proj.get("path"), hub, apply_high=apply_high)
        except Exception:  # noqa: BLE001 - one project must not break the sweep
            continue
        if r["applied"] or r["proposed"]:
            results.append(r)
    return results


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="python -m omli.roadmap.reconcile",
        description="Reconcile roadmap statuses against delivered work (hybrid gate).")
    ap.add_argument("--project", default=None, help="only this project id (default: all)")
    ap.add_argument("--propose-only", action="store_true",
                    help="never auto-apply; write every flip as a proposal instead")
    args = ap.parse_args(argv)

    projects = None
    if args.project:
        projects = [p for p in registered_projects() if p["id"] == args.project] or \
                   [{"id": args.project, "path": None}]
    results = run_due(projects=projects, apply_high=not args.propose_only)
    if not results:
        print("reconcile: nothing to do — every open requirement is unevidenced or already done")
        return 0
    for r in results:
        print(f"reconcile: {r['project']} — {r['applied']} auto-flipped, {r['proposed']} proposed"
              + (f"  (proposal: {r['proposal_path']})" if r["proposal_path"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
