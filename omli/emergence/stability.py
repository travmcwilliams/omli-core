"""Classify motifs by stability — which emergent patterns the system keeps reproducing.

A motif is scored on its *share within its family, per window*, not on raw counts: a busy
day and a quiet day should agree that "one work chain in three ends in an escalation loop"
is the same pattern. From that share series come three numbers and one label:

  * coverage  — fraction of analysed windows the motif appears in at all
  * variation — coefficient of variation (stdev / mean) of the share series; low means the
    system reproduces the motif at a steady RATE, which is what "stable" has to mean in a
    system with no coordinator to hold the rate steady
  * trend     — relative change in mean share, first half of the windows vs second half

  stable    — recurs widely, at a steady rate, and is not moving (an attractor)
  emerging  — share rising beyond the policy's trend delta
  decaying  — share falling beyond it
  volatile  — enough support to be real, but bursty or patchy
  rare      — below the support / window floor; noise, not a pattern

Deterministic and offline: no model call, and every cutoff comes from the policy pack.
Classification is a *description*. Nothing here feeds back into how the platform behaves —
reinforcing a detected pattern would be the auto-tuning Primitive 5 forbids.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Sequence

from omli.emergence.collect import Occurrence
from omli.emergence.schema import Thresholds

# The labels a motif can carry, ordered most- to least-settled. Report order and the
# reflection cap both follow this order, so the steadiest findings are never crowded out.
CLASSIFICATIONS: tuple[str, ...] = ("stable", "emerging", "decaying", "volatile", "rare")


@dataclass(frozen=True)
class MotifStability:
    """One motif's recurrence profile over the analysed windows."""

    family: str
    signature: str
    support: int
    windows_seen: int
    windows_total: int
    coverage: float
    mean_share: float
    variation: float
    trend: float
    classification: str
    first_window: str
    last_window: str
    refs: tuple[str, ...]

    @property
    def is_stable(self) -> bool:
        return self.classification == "stable"

    def to_dict(self) -> dict:
        return {
            "family": self.family,
            "signature": self.signature,
            "support": self.support,
            "windows_seen": self.windows_seen,
            "windows_total": self.windows_total,
            "coverage": round(self.coverage, 4),
            "mean_share": round(self.mean_share, 4),
            "variation": round(self.variation, 4),
            "trend": round(self.trend, 4),
            "classification": self.classification,
            "first_window": self.first_window,
            "last_window": self.last_window,
            "refs": list(self.refs),
        }


def _coefficient_of_variation(shares: Sequence[float]) -> float:
    """stdev / mean over the share series; 0.0 for a perfectly flat one.

    Population stdev (not sample): the windows analysed are the whole population under
    examination, not a draw from a larger one.
    """
    if not shares:
        return 0.0
    mean = sum(shares) / len(shares)
    if mean <= 0:
        return 0.0
    variance = sum((s - mean) ** 2 for s in shares) / len(shares)
    return math.sqrt(variance) / mean


def _trend(shares: Sequence[float]) -> float:
    """Relative change in mean share, first half of the windows vs second half.

    A motif that appears only in the later windows has no baseline to divide by; it is
    reported as a full +1.0 (arrived) rather than infinity, and the mirror case as -1.0
    (gone), so the number stays comparable against the policy's trend delta.
    """
    if len(shares) < 2:
        return 0.0
    half = len(shares) // 2
    early = shares[:half]
    late = shares[len(shares) - half:]
    early_mean = sum(early) / len(early)
    late_mean = sum(late) / len(late)
    if early_mean <= 0:
        return 1.0 if late_mean > 0 else 0.0
    return (late_mean - early_mean) / early_mean


def _classify(support: int, windows_seen: int, coverage: float,
              variation: float, trend: float, thresholds: Thresholds) -> str:
    if support < thresholds.min_support or windows_seen < thresholds.min_windows:
        return "rare"
    if (coverage >= thresholds.min_coverage
            and variation <= thresholds.max_variation
            and abs(trend) <= thresholds.trend_delta):
        return "stable"
    if trend > thresholds.trend_delta:
        return "emerging"
    if trend < -thresholds.trend_delta:
        return "decaying"
    return "volatile"


def classify(occurrences: Iterable[Occurrence], thresholds: Thresholds, *,
             max_refs: int = 6) -> tuple[MotifStability, ...]:
    """Reduce occurrences to one MotifStability per (family, signature).

    Ordered by classification (settled first), then support, then signature — a stable
    total order, so two runs over the same data produce byte-identical reports.
    """
    rows = list(occurrences)
    if not rows:
        return ()

    # Windows are analysed per family: the chain families and the event family are read
    # from different sources and need not cover the same days.
    family_windows: dict[str, set[str]] = defaultdict(set)
    family_window_totals: dict[tuple[str, str], int] = defaultdict(int)
    counts: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: defaultdict(int))
    refs: dict[tuple[str, str], list[str]] = defaultdict(list)

    for occurrence in rows:
        key = (occurrence.family, occurrence.signature)
        family_windows[occurrence.family].add(occurrence.window)
        family_window_totals[(occurrence.family, occurrence.window)] += 1
        counts[key][occurrence.window] += 1
        if len(refs[key]) < max_refs and occurrence.ref not in refs[key]:
            refs[key].append(occurrence.ref)

    out: list[MotifStability] = []
    for (family, signature), per_window in counts.items():
        windows = sorted(family_windows[family])
        shares = [
            per_window.get(window, 0) / family_window_totals[(family, window)]
            if family_window_totals[(family, window)] else 0.0
            for window in windows
        ]
        support = sum(per_window.values())
        seen = sorted(w for w, n in per_window.items() if n)
        coverage = len(seen) / len(windows) if windows else 0.0
        mean_share = sum(shares) / len(shares) if shares else 0.0
        variation = _coefficient_of_variation(shares)
        trend = _trend(shares)
        out.append(MotifStability(
            family=family, signature=signature, support=support,
            windows_seen=len(seen), windows_total=len(windows), coverage=coverage,
            mean_share=mean_share, variation=variation, trend=trend,
            classification=_classify(
                support, len(seen), coverage, variation, trend, thresholds),
            first_window=seen[0] if seen else "",
            last_window=seen[-1] if seen else "",
            refs=tuple(refs[(family, signature)]),
        ))

    order = {label: index for index, label in enumerate(CLASSIFICATIONS)}
    out.sort(key=lambda m: (order[m.classification], -m.support, m.signature))
    return tuple(out)


def summarize(motifs: Sequence[MotifStability]) -> dict:
    """Counts per classification and per family — the report's headline numbers."""
    by_class: dict[str, int] = {label: 0 for label in CLASSIFICATIONS}
    by_family: dict[str, int] = defaultdict(int)
    for motif in motifs:
        by_class[motif.classification] += 1
        by_family[motif.family] += 1
    return {
        "motifs": len(motifs),
        "by_classification": by_class,
        "by_family": dict(sorted(by_family.items())),
    }
