"""Branch health assessment — pack-driven colors and badges (Primitive 1).

Core owns the *shape* of a health record and the evaluation order; every hex,
threshold, and agent author name lives in ``packs/branch_health.yaml``.

Unmeasurable CI is reported as ``unknown``, never as healthy (gap ≠ green).
Fill color carries one meaning; badges carry orthogonal signals (needs_gate, head).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml

from omli.otel.conventions import (
    CICD_PIPELINE_NAME,
    CICD_PIPELINE_RESULT,
    CICD_SUCCESS_RESULTS,
    CICD_TERMINAL_RESULTS,
)
from omli.otel.normalize import NormalizedSpan, extract_spans_from_otlp_json, normalize_spans

DEFAULT_PACK = Path("packs/branch_health.yaml")
_REPO_ROOT = Path(__file__).resolve().parents[2]


class BranchHealthError(ValueError):
    """Pack unusable — fail loud rather than invent colors."""


@dataclass(frozen=True)
class FillStyle:
    state: str
    hex: str
    label: str
    meaning: str


@dataclass(frozen=True)
class Badge:
    id: str
    glyph: str
    label: str
    meaning: str


@dataclass(frozen=True)
class BranchHealthPack:
    pack_id: str
    pack_version: str
    stale_commits: int
    stale_days: float
    agent_authors: frozenset[str]
    fill_priority: tuple[str, ...]
    fills: Mapping[str, FillStyle]
    badges: Mapping[str, Badge]
    human_gate_markers: tuple[str, ...]
    ci_spans_path: Optional[str]


def load_branch_health_pack(path: str | Path | None = None) -> BranchHealthPack:
    p = Path(path) if path is not None else DEFAULT_PACK
    if not p.is_file():
        raise BranchHealthError(f"pack not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise BranchHealthError("pack root must be a mapping")
    meta = raw.get("metadata") or {}
    thr = raw.get("thresholds") or {}
    channels = raw.get("channels") or {}
    fill_raw = channels.get("fill") or {}
    badge_raw = channels.get("badge") or {}
    if not fill_raw:
        raise BranchHealthError("channels.fill must be non-empty")

    fills: dict[str, FillStyle] = {}
    for state, body in fill_raw.items():
        if not isinstance(body, Mapping) or "hex" not in body:
            raise BranchHealthError(f"fill.{state} needs hex")
        fills[str(state)] = FillStyle(
            state=str(state),
            hex=str(body["hex"]),
            label=str(body.get("label") or state),
            meaning=str(body.get("meaning") or ""),
        )
    badges: dict[str, Badge] = {}
    for bid, body in badge_raw.items():
        if not isinstance(body, Mapping):
            continue
        badges[str(bid)] = Badge(
            id=str(bid),
            glyph=str(body.get("glyph") or "•"),
            label=str(body.get("label") or bid),
            meaning=str(body.get("meaning") or ""),
        )
    prio = tuple(str(x) for x in (raw.get("fill_priority") or list(fills.keys())))
    authors = frozenset(str(a).lower() for a in (raw.get("agent_authors") or ()))
    markers = tuple(str(m) for m in (raw.get("human_gate_markers") or ()))
    ci_path = raw.get("ci_spans_path")
    return BranchHealthPack(
        pack_id=str(meta.get("pack_id") or "branch_health"),
        pack_version=str(meta.get("pack_version") or "0.0.0"),
        stale_commits=int(thr.get("stale_commits") or 40),
        stale_days=float(thr.get("stale_days") or 14),
        agent_authors=authors,
        fill_priority=prio,
        fills=fills,
        badges=badges,
        human_gate_markers=markers,
        ci_spans_path=str(ci_path) if ci_path else None,
    )


def _has_human_gate(message: str, markers: Sequence[str]) -> bool:
    msg = message or ""
    return any(m in msg for m in markers)


def load_ci_results_by_branch(
    pack: BranchHealthPack,
    *,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Map branch-ish keys → last terminal cicd.pipeline.result (lowercase).

    Looks for attributes ``git.branch``, ``branch``, or pipeline name suffix.
    Empty dict when path unset or unreadable — callers treat that as unknown CI.
    """
    if not pack.ci_spans_path:
        return {}
    root = repo_root or _REPO_ROOT
    path = Path(pack.ci_spans_path)
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(doc, list):
        spans = normalize_spans(doc)
    elif isinstance(doc, Mapping):
        spans = extract_spans_from_otlp_json(doc)
        if not spans and doc.get("spans"):
            spans = normalize_spans(doc["spans"])  # type: ignore[arg-type]
    else:
        return {}

    # Collect terminal pipeline results ordered by end time per key
    latest: dict[str, tuple[int, str]] = {}
    for s in spans:
        result = s.get(CICD_PIPELINE_RESULT)
        if result is None:
            continue
        result = str(result).lower()
        if result not in CICD_TERMINAL_RESULTS:
            continue
        keys: list[str] = []
        for attr in ("git.branch", "branch", "cicd.git.branch"):
            v = s.get(attr)
            if v:
                keys.append(str(v))
        pipe = s.get(CICD_PIPELINE_NAME)
        if pipe:
            keys.append(str(pipe))
        if not keys:
            continue
        end = s.end_time_unix_nano
        for k in keys:
            short = k.split("/")[-1] if "/" in k else k
            for candidate in (k, short):
                prev = latest.get(candidate)
                if prev is None or end >= prev[0]:
                    latest[candidate] = (end, result)
    return {k: v for k, (_, v) in latest.items()}


def assess_branch(
    branch: Mapping[str, Any],
    pack: BranchHealthPack,
    *,
    now: Optional[float] = None,
    ci_by_branch: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Return a JSON-ready health record for one gittree branch dict."""
    now = time.time() if now is None else now
    ci_map = ci_by_branch or {}
    name = str(branch.get("name") or "")
    short = name.split("/", 1)[-1] if name.startswith("origin/") else name
    last = branch.get("last") or {}
    last_t = float(last.get("t") or 0)
    age_days = max(0.0, (now - last_t) / 86400.0) if last_t else 0.0
    behind = int(branch.get("behind") or 0)
    author = str(last.get("a") or "")
    subject = str(last.get("m") or "")

    reasons: list[str] = []
    candidates: set[str] = set()

    if branch.get("is_trunk") or branch.get("merged"):
        candidates.add("merged")
        reasons.append("no unmerged commits vs trunk")
    if branch.get("kind") == "remote":
        candidates.add("remote")
        reasons.append("remote-only branch")

    # Stale axis (git)
    if not branch.get("is_trunk") and not branch.get("merged"):
        if behind > pack.stale_commits:
            candidates.add("stale")
            reasons.append(f"behind trunk by {behind} commits (>{pack.stale_commits})")
        if last_t and age_days > pack.stale_days:
            candidates.add("stale")
            reasons.append(f"last commit {age_days:.1f}d ago (>{pack.stale_days}d)")

    # CI axis
    ci_result = ci_map.get(name) or ci_map.get(short)
    if ci_result is None:
        if not (branch.get("is_trunk") or branch.get("merged")):
            candidates.add("unknown")
            reasons.append("CI not measured")
        ci_status = "unknown"
    elif ci_result in CICD_SUCCESS_RESULTS:
        candidates.add("healthy")
        reasons.append(f"CI result={ci_result}")
        ci_status = "success"
    else:
        candidates.add("failed")
        reasons.append(f"CI result={ci_result}")
        ci_status = ci_result

    # Pick fill by pack priority
    fill_state = "unknown"
    for state in pack.fill_priority:
        if state in candidates and state in pack.fills:
            fill_state = state
            break
    else:
        # Fallback order
        for state in ("failed", "stale", "unknown", "healthy", "merged", "remote"):
            if state in candidates and state in pack.fills:
                fill_state = state
                break
    style = pack.fills[fill_state]

    badges_out: list[dict[str, str]] = []
    if branch.get("is_head") and "head" in pack.badges:
        b = pack.badges["head"]
        badges_out.append(
            {"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning}
        )
    if (
        author
        and author.lower() in pack.agent_authors
        and not _has_human_gate(subject, pack.human_gate_markers)
        and "needs_gate" in pack.badges
    ):
        b = pack.badges["needs_gate"]
        badges_out.append(
            {"id": b.id, "glyph": b.glyph, "label": b.label, "meaning": b.meaning}
        )
        reasons.append(f"agent author {author!r} without human-gate marker")

    return {
        "state": fill_state,
        "hex": style.hex,
        "label": style.label,
        "meaning": style.meaning,
        "ci": ci_status,
        "age_days": round(age_days, 2),
        "behind": behind,
        "badges": badges_out,
        "reasons": reasons,
        "pack_id": pack.pack_id,
        "pack_version": pack.pack_version,
    }


def attach_health(
    snapshot: dict[str, Any],
    pack: BranchHealthPack,
    *,
    now: Optional[float] = None,
    ci_by_branch: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Mutate snapshot branches with ``health`` and add legend metadata."""
    ci = ci_by_branch if ci_by_branch is not None else load_ci_results_by_branch(pack)
    now = time.time() if now is None else now
    for b in snapshot.get("branches") or []:
        if isinstance(b, dict):
            b["health"] = assess_branch(b, pack, now=now, ci_by_branch=ci)
    snapshot["health_legend"] = {
        "pack_id": pack.pack_id,
        "pack_version": pack.pack_version,
        "fill": [
            {
                "state": s.state,
                "hex": s.hex,
                "label": s.label,
                "meaning": s.meaning,
            }
            for s in pack.fills.values()
        ],
        "badge": [
            {
                "id": b.id,
                "glyph": b.glyph,
                "label": b.label,
                "meaning": b.meaning,
            }
            for b in pack.badges.values()
        ],
        "ci_measured": bool(ci),
    }
    return snapshot
