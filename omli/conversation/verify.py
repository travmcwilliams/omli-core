"""Deterministic verification gate: compare a candidate series against a reference.

This is the Chain-of-Verification step (Primitive 2): a cheap, rule-based comparison of
two daily series — a *candidate* signal we are validating against a *reference* signal we
treat as ground truth. It computes correlation, coverage, and sign agreement, then decides
`verified` against thresholds it is *handed* (the thresholds themselves live in a pack).

No model, no network, no domain knowledge: just two lists of (date, value) points in,
metrics out. stdlib only — the repo deliberately has no numpy/pandas dependency.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping, Optional, Sequence, Tuple

# A series is a sequence of (ISO-date-string, value) points.
Point = Tuple[str, float]


def _to_date(raw: str) -> Optional[date]:
    """Parse an ISO date; tolerate a trailing time component ('2021-06-15T00:00:00')."""
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _clean(series: Sequence[Point]) -> "dict[date, float]":
    """Drop unparseable/None points; keep the last value seen for a duplicate date."""
    out: dict[date, float] = {}
    for raw_day, raw_val in series:
        day = _to_date(raw_day)
        if day is None or raw_val is None:
            continue
        try:
            out[day] = float(raw_val)
        except (TypeError, ValueError):
            continue
    return out


def _span_years(days: "Sequence[date]") -> float:
    if len(days) < 2:
        return 0.0
    return (max(days) - min(days)).days / 365.25


def _pearson(xs: "Sequence[float]", ys: "Sequence[float]") -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0.0 or syy == 0.0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / (sxx ** 0.5 * syy ** 0.5)


def _sign_agreement(
    days: "Sequence[date]", a: "Mapping[date, float]", b: "Mapping[date, float]"
) -> Optional[float]:
    """Fraction of consecutive overlapping days where both series move the same direction."""
    if len(days) < 2:
        return None
    agree = 0
    total = 0
    for prev, cur in zip(days, days[1:]):
        da = a[cur] - a[prev]
        db = b[cur] - b[prev]
        if da == 0.0 and db == 0.0:
            agree += 1
        elif (da > 0) == (db > 0) and da != 0.0 and db != 0.0:
            agree += 1
        total += 1
    return agree / total if total else None


def _meets(metrics: "Mapping[str, Any]", thresholds: "Mapping[str, float]") -> bool:
    """Honest gate: defined + joinable + adequate coverage. Edge is NOT required, so a
    `min_correlation` of 0 passes any finite correlation."""
    if metrics["n_overlap"] < 2:
        return False
    corr = metrics["correlation"]
    if corr is None:
        return False
    if metrics["coverage_years_candidate"] < thresholds.get("min_coverage_years", 0.0):
        return False
    if metrics["coverage_years_reference"] < thresholds.get("min_coverage_years", 0.0):
        return False
    if metrics["coverage_years_overlap"] < thresholds.get("min_overlap_years", 0.0):
        return False
    if abs(corr) < thresholds.get("min_correlation", 0.0):
        return False
    sign = metrics["sign_agreement"]
    if thresholds.get("min_sign_agreement", 0.0) > 0.0:
        if sign is None or sign < thresholds["min_sign_agreement"]:
            return False
    return True


def verify_series(
    candidate: Sequence[Point],
    reference: Sequence[Point],
    *,
    thresholds: Optional[Mapping[str, float]] = None,
) -> "dict[str, Any]":
    """Compare two daily series and report deterministic verification metrics.

    Returns a JSON-able dict (so it can be stamped straight into an artifact payload):
    point counts, coverage in years for each series and their overlap, Pearson
    correlation and sign-agreement over the overlap, and a `verified` boolean computed
    against `thresholds`.
    """
    thresholds = dict(thresholds or {})
    cand = _clean(candidate)
    ref = _clean(reference)
    common = sorted(set(cand) & set(ref))
    cvals = [cand[d] for d in common]
    rvals = [ref[d] for d in common]

    metrics: dict[str, Any] = {
        "n_candidate": len(cand),
        "n_reference": len(ref),
        "n_overlap": len(common),
        "coverage_years_candidate": round(_span_years(list(cand)), 4),
        "coverage_years_reference": round(_span_years(list(ref)), 4),
        "coverage_years_overlap": round(_span_years(common), 4),
        "correlation": None if _pearson(cvals, rvals) is None else round(_pearson(cvals, rvals), 6),
        "sign_agreement": None if _sign_agreement(common, cand, ref) is None
        else round(_sign_agreement(common, cand, ref), 6),
    }
    metrics["verified"] = _meets(metrics, thresholds)
    return metrics
