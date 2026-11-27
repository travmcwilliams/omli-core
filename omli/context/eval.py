"""Context evaluation — score the QUALITY of synced context, not just its plumbing.

`test_context_sync.py` proves the pipe works (right file, right hash, idempotent,
identity resolves). It says nothing about whether the context is any *good*: a synced
`.aimli/context.md` can be stale, wrong, bloated, or project-blind and every sync test
still passes. That is exactly the failure that makes a fresh (or post-compaction) session
expensive — the cache exists but you can't trust it, so you re-explore the repo anyway.

This module makes context quality measurable. All metrics here are DETERMINISTIC — no
model call — so they run in CI and on every sync:

  * integrity   — the synced copy still equals what the hub composes now (no tamper)
  * fresh       — the synced version matches the current composed version (no drift)
  * has_overlay — project-specific truth exists, not just the shared base layer
  * coverage    — the composed context covers the rubric's required topics
  * groundedness— file paths the context claims actually resolve under the project root
  * budget      — the context fits the token budget it pays every session

`health` folds these into one [0,1] score per project, judged against the rubric's
pass_threshold. The expensive, model-graded A/B against a cold-start baseline (probe
efficacy) is a separate tier that reuses these scores as its cheap pre-filter.

Generic by construction (Primitive 1): no project names, no domain strings. The rubric
is data (`context/eval_rubric.yaml`); this code only knows the *shape* of a rubric.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from omli.context.composer import compose, context_dir, hub_root
from omli.context.sync import _AIMLI_DIR, _CONTEXT_FILE, _VERSION_FILE
from omli.ingest.registry import ProjectEntry

DEFAULT_RUBRIC = "context/eval_rubric.yaml"
SCORECARD_LOG = "var/context_eval.jsonl"


# --------------------------------------------------------------------------- #
# Rubric (data) — what "good context" means.
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Rubric:
    token_budget: int
    pass_threshold: float
    claim_extensions: Tuple[str, ...]
    required_topics: Tuple[Dict[str, Any], ...]

    @property
    def total_weight(self) -> int:
        return sum(int(t.get("weight", 1)) for t in self.required_topics) or 1


def load_rubric(hub: Optional[Path] = None, path: Optional[str | Path] = None) -> Rubric:
    hub = hub or hub_root()
    rp = Path(path) if path else hub / DEFAULT_RUBRIC
    data = yaml.safe_load(rp.read_text(encoding="utf-8")) or {}
    return Rubric(
        token_budget=int(data.get("token_budget", 1600)),
        pass_threshold=float(data.get("pass_threshold", 0.80)),
        claim_extensions=tuple(
            str(e).lower().lstrip(".") for e in data.get("claim_extensions", ())
        ),
        required_topics=tuple(data.get("required_topics", ())),
    )


# --------------------------------------------------------------------------- #
# Deterministic metric helpers.
# --------------------------------------------------------------------------- #
def estimate_tokens(text: str) -> int:
    """~1.3 tokens per whitespace word — the same heuristic the viz harness uses."""
    return int(len(text.split()) * 1.3)


def _coverage(rubric: Rubric, payload: str) -> Tuple[float, Tuple[str, ...]]:
    missing: List[str] = []
    got = 0
    for t in rubric.required_topics:
        if any(re.search(p, payload, re.IGNORECASE) for p in t.get("any", ())):
            got += int(t.get("weight", 1))
        else:
            missing.append(str(t.get("id", "?")))
    return round(got / rubric.total_weight, 3), tuple(missing)


def _claim_pattern(exts: Tuple[str, ...]) -> re.Pattern:
    alt = "|".join(re.escape(e) for e in exts) or "py"
    return re.compile(r"([A-Za-z0-9_./\\-]+\.(?:" + alt + r"))", re.IGNORECASE)


def _extract_claims(text: str, exts: Tuple[str, ...]) -> List[str]:
    out: List[str] = []
    for m in _claim_pattern(exts).finditer(text):
        raw = m.group(1).replace("\\", "/").strip("./").rstrip(".,;:)")
        # Only verify real RELATIVE paths (they contain a separator). A bare filename
        # ("base.md", "market.db") is usually a rhetorical mention, not a checkable
        # claim about THIS repo's layout — counting it would be noise, not drift.
        if "/" in raw and raw not in out:
            out.append(raw)
    return out


def _groundedness(
    overlay_text: str, project_root: Path, exts: Tuple[str, ...]
) -> Tuple[float, int, Tuple[str, ...]]:
    claims = _extract_claims(overlay_text, exts)
    unresolved = [c for c in claims if not (project_root / c).exists()]
    total = len(claims)
    score = 1.0 if total == 0 else round((total - len(unresolved)) / total, 3)
    return score, total, tuple(unresolved)


# --------------------------------------------------------------------------- #
# The score.
# --------------------------------------------------------------------------- #
@dataclass
class ContextScore:
    project: str
    synced: bool
    has_overlay: bool
    integrity_ok: bool
    fresh: bool
    composed_version: str
    synced_version: Optional[str]
    tokens: int
    budget_ok: bool
    coverage: float
    missing_topics: Tuple[str, ...]
    groundedness: float
    claims_total: int
    unresolved_claims: Tuple[str, ...]
    health: float
    flags: Tuple[str, ...]


def _health(s: "ContextScore") -> float:
    if not s.synced:
        return 0.0
    parts = [
        1.0 if s.integrity_ok else 0.0,
        s.coverage,
        s.groundedness,
        1.0 if s.budget_ok else 0.0,
        1.0 if s.has_overlay else 0.0,
    ]
    return round(sum(parts) / len(parts), 3)


def evaluate_entry(entry: ProjectEntry, hub: Optional[Path] = None,
                   rubric: Optional[Rubric] = None) -> ContextScore:
    hub = hub or hub_root()
    rubric = rubric or load_rubric(hub)
    cdir = context_dir(hub)
    composed = compose(entry.name, cdir)
    project_root = Path(entry.path)

    has_overlay = f"projects/{entry.name}.md" in composed.parts
    overlay_text = ""
    overlay_file = cdir / "projects" / f"{entry.name}.md"
    if overlay_file.exists():
        overlay_text = overlay_file.read_text(encoding="utf-8")

    # --- integrity + freshness (the cache-trust check) ---------------------
    ctx_path = project_root / _AIMLI_DIR / _CONTEXT_FILE
    ver_path = project_root / _AIMLI_DIR / _VERSION_FILE
    synced = ctx_path.exists()
    synced_version: Optional[str] = None
    tamper_free = False
    if synced:
        body = ctx_path.read_text(encoding="utf-8")
        tamper_free = composed.payload in body
        if ver_path.exists():
            try:
                synced_version = json.loads(
                    ver_path.read_text(encoding="utf-8")).get("version")
            except (ValueError, OSError):
                synced_version = None
    fresh = synced_version == composed.version
    integrity_ok = synced and tamper_free and fresh

    # --- coverage / groundedness / budget ----------------------------------
    coverage, missing = _coverage(rubric, composed.payload)
    grounded, claims_total, unresolved = _groundedness(
        overlay_text, project_root, rubric.claim_extensions)
    tokens = estimate_tokens(composed.payload)
    budget_ok = tokens <= rubric.token_budget

    score = ContextScore(
        project=entry.name, synced=synced, has_overlay=has_overlay,
        integrity_ok=integrity_ok, fresh=fresh,
        composed_version=composed.version, synced_version=synced_version,
        tokens=tokens, budget_ok=budget_ok,
        coverage=coverage, missing_topics=missing,
        groundedness=grounded, claims_total=claims_total, unresolved_claims=unresolved,
        health=0.0, flags=(),
    )
    score.health = _health(score)
    score.flags = _flags(score, rubric)
    return score


def _flags(s: ContextScore, rubric: Rubric) -> Tuple[str, ...]:
    f: List[str] = []
    if not s.synced:
        f.append("NOT-SYNCED")
    if s.synced and not s.fresh:
        f.append("STALE")            # synced copy lags the hub -> drift
    if s.synced and s.fresh is False:
        pass
    if s.synced and not s.integrity_ok and s.fresh:
        f.append("TAMPERED")         # fresh version but body edited locally
    if not s.has_overlay:
        f.append("NO-OVERLAY")       # generic base only -> project-blind
    if not s.budget_ok:
        f.append(f"OVER-BUDGET(>{rubric.token_budget})")
    if s.claims_total and s.unresolved_claims:
        f.append(f"DANGLING-CLAIMS({len(s.unresolved_claims)})")
    if s.missing_topics:
        f.append("MISSING:" + ",".join(s.missing_topics))
    return tuple(f)


def evaluate_all(hub: Optional[Path] = None,
                 rubric: Optional[Rubric] = None) -> List[ContextScore]:
    from omli.context.sync import active_entries
    hub = hub or hub_root()
    rubric = rubric or load_rubric(hub)
    return [evaluate_entry(e, hub, rubric) for e in active_entries(hub)]


# --------------------------------------------------------------------------- #
# Reporting + persistence.
# --------------------------------------------------------------------------- #
def portfolio_summary(scores: List[ContextScore], rubric: Rubric) -> Dict[str, Any]:
    n = len(scores) or 1
    passing = [s for s in scores if s.health >= rubric.pass_threshold and s.integrity_ok]
    return {
        "projects": len(scores),
        "synced": sum(1 for s in scores if s.synced),
        "with_overlay": sum(1 for s in scores if s.has_overlay),
        "integrity_ok": sum(1 for s in scores if s.integrity_ok),
        "passing": len(passing),
        "pass_threshold": rubric.pass_threshold,
        "mean_health": round(sum(s.health for s in scores) / n, 3),
    }


def render(scores: List[ContextScore], rubric: Rubric) -> str:
    head = (f"{'project':26} {'sync':4} {'ovl':3} {'integ':5} "
            f"{'cov':5} {'grnd':5} {'tok':5} {'health':6}  flags")
    lines = [head, "-" * len(head)]
    for s in sorted(scores, key=lambda x: x.health):
        lines.append(
            f"{s.project:26.26} "
            f"{'ok' if s.synced else '--':4} "
            f"{'ok' if s.has_overlay else '--':3} "
            f"{'ok' if s.integrity_ok else 'NO':5} "
            f"{s.coverage:<5.2f} {s.groundedness:<5.2f} {s.tokens:<5} "
            f"{s.health:<6.2f} {' '.join(s.flags)}"
        )
    su = portfolio_summary(scores, rubric)
    lines.append("-" * len(head))
    lines.append(
        f"portfolio: {su['passing']}/{su['projects']} passing "
        f"(>= {su['pass_threshold']:.2f})  | synced {su['synced']}  "
        f"overlay {su['with_overlay']}  integrity {su['integrity_ok']}  "
        f"mean_health {su['mean_health']:.2f}")
    return "\n".join(lines)


def scores_to_json(scores: List[ContextScore]) -> List[Dict[str, Any]]:
    return [asdict(s) for s in scores]


def write_scorecard(scores: List[ContextScore], rubric: Rubric,
                    hub: Optional[Path] = None) -> Path:
    hub = hub or hub_root()
    path = hub / SCORECARD_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "at": datetime.now(timezone.utc).isoformat(),
        "summary": portfolio_summary(scores, rubric),
        "scores": scores_to_json(scores),
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=list) + "\n")
    return path
