"""run_observatory — collect motifs, classify their stability, record the report.

The observatory is read-only over the platform: it reduces the artifact chain and the
event log and writes exactly two things, both append-only and both inert:

  * an ``EmergenceReport`` in ``var/emergence.jsonl`` (opt-in, ``record=True``) — the
    observation itself, stamped with the policy id + version it was classified under, so
    an old report stays interpretable after a threshold is re-versioned;
  * UNAPPROVED lessons via the Reflector (opt-in, ``reflect=True``) — the only admissible
    form of "act on a detected pattern". The Reflector is the sole memory writer
    (Primitive 5) and a lesson is a suggestion a human promotes.

What it deliberately does NOT do: reinforce a stable pattern by writing it back into pack
defaults, routing hints, or thresholds. That is the "self-organizing" reading the design
note (docs/design/complexity-emergence-clarification.md, R3) rules out for v1 — a system
that retunes itself on its own observations is the auto-tuning anti-pattern, and it also
destroys the measurement, because the next window is no longer independent of the last.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from omli.agents.reflector import MemoryStore, Reflector

# Where the dashboard keeps learned lessons (the public reflector names no default path).
LESSONS_LOG = "var/lessons.jsonl"
from omli.emergence.collect import (
    CollectionStats,
    collect_occurrences,
    completeness_by_producer,
    restrict_to_recent,
)
from omli.emergence.schema import ObservatoryPolicy, load_policy
from omli.emergence.stability import MotifStability, classify, summarize

EMERGENCE_LOG = "var/emergence.jsonl"
ARTIFACTS_LOG = "var/artifacts.jsonl"
EVENTS_DIR = "var/events"
POLICY_PACK = "packs/emergence_observatory.yaml"

# Lessons filed by a --reflect run carry this category so a human can filter the memory log
# for observatory suggestions and tell them apart from sprint-retro lessons.
LESSON_CATEGORY = "emergence"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class EmergenceReport:
    """One immutable observation of the platform's system-level patterns."""

    policy_ref: str
    stats: dict
    summary: dict
    motifs: tuple[dict, ...]
    lesson_ids: tuple[str, ...] = ()
    lessons_suppressed: int = 0
    # Chain completeness per producer, when the policy states what a complete chain needs.
    completeness: tuple[dict, ...] = ()
    created_at: str = field(default_factory=_utc_now_iso)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "policy_ref": self.policy_ref,
            "stats": self.stats, "summary": self.summary,
            "motifs": list(self.motifs),
            "lesson_ids": list(self.lesson_ids),
            "lessons_suppressed": self.lessons_suppressed,
            "completeness": list(self.completeness),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "EmergenceReport":
        return cls(
            policy_ref=data.get("policy_ref", ""),
            stats=data.get("stats", {}) or {},
            summary=data.get("summary", {}) or {},
            motifs=tuple(data.get("motifs", []) or []),
            lesson_ids=tuple(data.get("lesson_ids", []) or []),
            lessons_suppressed=int(data.get("lessons_suppressed", 0) or 0),
            completeness=tuple(data.get("completeness", []) or []),
            created_at=data.get("created_at", _utc_now_iso()),
            id=data.get("id") or uuid.uuid4().hex,
        )


class ObservatoryStore:
    """Append-only store of emergence reports (``var/emergence.jsonl``).

    Deliberately missing, like every other store here: update / delete. A later
    observation is a new report, never an edit to an old one — the whole value of a
    series of reports is that the earlier ones still say what they said.
    """

    def __init__(self, path: str | Path = EMERGENCE_LOG) -> None:
        self._path = Path(path)
        self._items: list[EmergenceReport] = []
        if self._path.exists():
            for line in self._path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    self._items.append(EmergenceReport.from_dict(json.loads(line)))
                except json.JSONDecodeError:
                    continue

    def record(self, report: EmergenceReport) -> EmergenceReport:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(report.to_dict()) + "\n")
        self._items.append(report)
        return report

    def all(self) -> tuple[EmergenceReport, ...]:
        return tuple(self._items)

    def latest(self) -> Optional[EmergenceReport]:
        return self._items[-1] if self._items else None


def _lesson_text(motif: MotifStability) -> str:
    """One sentence a human can act on, in the motif's own numbers."""
    share = round(100 * motif.mean_share)
    where = f"{motif.windows_seen}/{motif.windows_total} windows"
    if motif.classification == "stable":
        return (f"Stable {motif.family} pattern ({where}, ~{share}% of {motif.family} "
                f"occurrences, variation {motif.variation:.2f}): {motif.signature}. "
                f"The platform reproduces this shape without anything directing it — "
                f"treat it as the current normal, and review whether it is the normal "
                f"you want.")
    if motif.classification == "emerging":
        return (f"Emerging {motif.family} pattern ({where}, share up "
                f"{round(100 * motif.trend)}% across the analysed windows): "
                f"{motif.signature}. Something changed recently — confirm the cause "
                f"before it settles into the platform's normal.")
    if motif.classification == "decaying":
        return (f"Decaying {motif.family} pattern ({where}, share down "
                f"{abs(round(100 * motif.trend))}%): {motif.signature}. A shape the "
                f"platform used to reproduce is disappearing — confirm that is intended "
                f"and not a silently broken path.")
    return (f"Volatile {motif.family} pattern ({where}, variation "
            f"{motif.variation:.2f}): {motif.signature}. Real but bursty — worth a look "
            f"only if the burstiness itself is the problem.")


def _reflect(motifs: Sequence[MotifStability], policy: ObservatoryPolicy,
             lessons_path: str | Path) -> tuple[list[str], int]:
    """File UNAPPROVED lessons for the most settled motifs. Returns (ids, suppressed)."""
    candidates = [m for m in motifs if m.classification != "rare"]
    cap = policy.reflection.max_lessons
    memory = MemoryStore(lessons_path)
    reflector = Reflector(memory)
    ids: list[str] = []
    for motif in candidates[:cap]:
        lesson = reflector.reflect(
            _lesson_text(motif),
            source_artifact_ids=tuple(motif.refs[:policy.reflection.max_refs_per_lesson]),
            project="omli",
            category=LESSON_CATEGORY,
            tags=(motif.family, motif.classification),
        )
        ids.append(lesson.id)
    return ids, max(0, len(candidates) - cap)


def run_observatory(*, policy: Optional[ObservatoryPolicy] = None,
                    policy_path: str | Path = POLICY_PACK,
                    artifacts_path: str | Path = ARTIFACTS_LOG,
                    events_dir: str | Path = EVENTS_DIR,
                    lookback: Optional[int] = None,
                    record: bool = False,
                    reflect: bool = False,
                    reports_path: str | Path = EMERGENCE_LOG,
                    lessons_path: str | Path = LESSONS_LOG,
                    ) -> tuple[EmergenceReport, tuple[MotifStability, ...]]:
    """Observe the platform's emergent patterns once. Returns (report, motifs).

    Pure read unless `record` / `reflect` are asked for: by default this changes nothing at
    all, which is the property that lets it be run freely against live state.

    `lookback` overrides the policy's window count for a single run (a wider or narrower
    look at the same data); it never edits the pack.
    """
    active = policy if policy is not None else load_policy(policy_path)
    windows = lookback if lookback is not None else active.window.lookback

    occurrences, stats = collect_occurrences(
        active, artifacts_path=artifacts_path, events_dir=events_dir, lookback=windows)
    occurrences = restrict_to_recent(occurrences, windows)
    motifs = classify(
        occurrences, active.thresholds, max_refs=active.reflection.max_refs_per_lesson)

    lesson_ids: list[str] = []
    suppressed = 0
    if reflect:
        lesson_ids, suppressed = _reflect(motifs, active, lessons_path)

    chain_spec = active.motif("chain")
    completeness = completeness_by_producer(
        occurrences, chain_spec.requires if chain_spec else ())

    report = EmergenceReport(
        policy_ref=active.ref,
        stats=_stats_dict(stats, occurrences, windows, active),
        summary=summarize(motifs),
        motifs=tuple(m.to_dict() for m in motifs),
        lesson_ids=tuple(lesson_ids),
        lessons_suppressed=suppressed,
        completeness=tuple(row.to_dict() for row in completeness),
    )
    if record:
        ObservatoryStore(reports_path).record(report)
    return report, motifs


def _stats_dict(stats: CollectionStats, occurrences: Sequence, windows: int,
                policy: ObservatoryPolicy) -> dict:
    return {
        **stats.to_dict(),
        "occurrences": len(occurrences),
        "lookback_windows": windows,
        "families": list(policy.enabled_families),
    }
